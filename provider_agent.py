"""Use local or model-assisted policy retrieval to answer provider questions."""

from dataclasses import replace
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from neon_db import connect_neon
from openai_planner import interpret_question, request_openai
from profile_search import STATES, ProfileSearch, describe_filters, parse_profile_search, search_profiles
from provider_knowledge import Policy, retrieve_policy


TABLE = 'public."New_provider"'
FAST_WORDS = set(
    "a all an and are at can city contact could count details email either fetch find for from get has have having how "
    "i in info is list many me of one or phone please profile profiles provider providers records resume resumes "
    "show state stored that the their to want which who whose with without".split()
)


class LookupState(TypedDict, total=False):
    question: str
    policies: tuple[Policy, ...]
    search: ProfileSearch
    result: dict
    interpreted_by: str


def plan_provider_search(question, policies):
    keys = {policy.key for policy in policies}
    if not {"source", "contact"} <= keys:
        raise ValueError("The active provider policy could not be loaded.")
    if re.search(r"\b(delete|update|insert|truncate|alter|drop)\b", question, re.I):
        raise ValueError("This search accepts provider lookup questions.")
    if re.search(r"\b(specialt(?:y|ies)|salary|years of experience|zip code)\b", question, re.I):
        raise ValueError("Ask for a state, city, credential, or stored resume.")
    search = parse_profile_search(f"Show providers {question}") or ProfileSearch(
        count_only=bool(re.search(r"\b(how many|count)\b", question, re.I))
    )
    roles = [policy for policy in policies if policy.credentials]
    if not roles and re.search(r"\b(nurse(?:s)?|doctor(?:s)?|physician(?:s)?|therapist(?:s)?)\b", question, re.I):
        raise ValueError("Specify a credential such as Registered Nurse (RN), LPN, CNA, NP, or CRNA.")
    if search.state or search.city:
        if "location" not in keys:
            raise ValueError("Specify a state or city for the location search.")
    if search.has_resume is not None and "resume" not in keys:
        raise ValueError("The stored resume rule could not be loaded.")
    if roles:
        search = replace(search, credentials=tuple(dict.fromkeys(
            code for policy in roles for code in policy.credentials
        )), credential_label=" or ".join(policy.label for policy in roles))
    if not (search.state or search.city or search.credentials or search.has_resume is not None or search.has_contact):
        if not re.fullmatch(r"\s*(?:please\s+)?(?:show|find|list|get)\s+(?:me\s+)?(?:all\s+)?providers[.?!]?\s*",
                            question, re.I):
            raise ValueError("Try “Show Registered Nurses in Alabama” or “Show providers in Alabama who have resumes.”")
        search = replace(search, has_contact=True)
    if search.count_only and not search.state:
        raise ValueError("Include a state for an exact provider count.")
    return search


def fast_search(question, policies):
    try:
        search = plan_provider_search(question, policies)
    except ValueError:
        return None
    allowed = FAST_WORDS | {word for policy in policies if policy.key != "location" for alias in policy.aliases
                            for word in re.findall(r"\w+", alias.casefold())}
    if search.state:
        allowed.add(STATES[search.state].casefold())
    for location in (search.state, search.city):
        if location:
            allowed.update(re.findall(r"\w+", location.casefold()))
    words = re.findall(r"\w+", question.casefold().replace("é", "e"))
    return search if all(word in allowed for word in words) else None


def ask_providers(url, question, *, connect=connect_neon, lookup=search_profiles, model_request=request_openai):
    if re.search(r"\b(delete|update|insert|truncate|alter|drop)\b", question, re.I):
        raise ValueError("This search accepts provider lookup questions.")

    def retrieve(state):
        return {"policies": retrieve_policy(state["question"])}

    def plan(state):
        search = fast_search(state["question"], state["policies"])
        if search is not None:
            return {"search": search, "interpreted_by": "Local search"}
        search = interpret_question(state["question"], state["policies"], request=model_request, database_url=url)
        return {"search": search, "interpreted_by": "OpenAI with retrieved policies"}

    def query(state):
        return {"result": lookup(url, TABLE, state["search"], connect=connect)}

    graph = StateGraph(LookupState)
    graph.add_node("retrieve", retrieve)
    graph.add_node("plan", plan)
    graph.add_node("query", query)
    graph.add_edge(START, "retrieve")
    graph.add_edge("retrieve", "plan")
    graph.add_edge("plan", "query")
    graph.add_edge("query", END)
    with tracing_context(enabled=False):
        state = graph.compile().invoke({"question": question})
    result = state["result"]
    filters = describe_filters(state["search"], require_contact=True)
    if result.get("group_by"):
        label = "cities" if result["group_by"] == "city" else "credentials"
        answer = (f"Matching providers by {label}." if result["rows"]
                  else "No providers had a recorded value for this breakdown.")
    elif result["total"] is None:
        answer = f"Showing {len(result['rows'])} matching providers. More matches are available."
    elif result["total"] == 0:
        answer = "No providers matched these filters."
    else:
        answer = f"{result['total']:,} matching providers."
    return {**result, "answer": answer, "filters": filters,
            "interpreted_by": state["interpreted_by"],
            "sources": [policy.guidance for policy in state["policies"]]}
