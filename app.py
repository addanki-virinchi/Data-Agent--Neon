"""Single-question Streamlit interface for the Neon provider agent."""

import psycopg
import streamlit as st
from dotenv import dotenv_values

from local_db import PROJECT_DIR
from neon_db import connect_neon
from provider_agent import TABLE, ask_providers
from profile_search import load_provider_details


st.set_page_config(page_title="Provider Search", layout="wide")
st.title("Provider Search")
st.caption(f"Neon · {TABLE}")


def saved_neon_url():
    settings = dotenv_values(PROJECT_DIR / ".env", encoding="utf-8-sig", interpolate=False)
    url = settings.get("DATABASE_URL") or settings.get("NEON_DATABASE_URL")
    if not url:
        raise ValueError("Set DATABASE_URL in the app’s .env file to connect to Neon.")
    return url


with st.form("provider_lookup"):
    question = st.text_input("Question", placeholder="Show me Registered Nurses in Alabama", max_chars=500)
    submitted = st.form_submit_button("Search", type="primary")

if submitted:
    st.session_state.pop("provider_answer", None)
    st.session_state.pop("provider_details", None)
    if not question.strip():
        st.info("Enter a provider question to search.")
    else:
        try:
            with st.spinner("Searching providers…"):
                st.session_state.provider_answer = ask_providers(saved_neon_url(), question.strip())
        except ValueError as error:
            st.info(str(error))
        except psycopg.errors.QueryCanceled:
            st.info("The search took longer than expected. Try listing providers or adding a state or credential.")
        except (psycopg.Error, OSError):
            st.info("The search couldn’t connect to Neon. Check the saved connection and try again.")

if result := st.session_state.get("provider_answer"):
    st.subheader(result["answer"])
    st.text(" · ".join(result["filters"]))
    if result.get("interpreted_by") == "OpenAI with retrieved policies":
        st.caption("Question interpreted with OpenAI and retrieved policies.")
    if result["rows"] and result.get("group_by"):
        st.dataframe(result["rows"], hide_index=True)
    elif result["rows"]:
        if st.session_state.get("provider_details") is None:
            if st.button("Show all columns"):
                try:
                    with st.spinner("Loading provider details…"):
                        ids = [row["provider_id"] for row in result["rows"]]
                        st.session_state.provider_details = load_provider_details(
                            saved_neon_url(), ids, connect=connect_neon
                        )
                except (psycopg.Error, ValueError, OSError):
                    st.info("Provider details couldn’t load. The summary is still available.")
        elif st.button("Show summary"):
            st.session_state.pop("provider_details", None)

        details = st.session_state.get("provider_details")
        if details is None:
            st.dataframe(result["rows"], hide_index=True)
        elif details:
            st.dataframe(details, hide_index=True)
        else:
            st.info("The providers on this page no longer meet the contact rule. Run the search again.")
