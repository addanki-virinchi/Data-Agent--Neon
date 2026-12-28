"""Code-owned policies and vocabulary used by the provider lookup."""

from dataclasses import dataclass
import re

from profile_search import STATES


@dataclass(frozen=True)
class Policy:
    key: str
    aliases: tuple[str, ...]
    guidance: str
    credentials: tuple[str, ...] = ()
    label: str = ""


POLICIES = (
    Policy("source", (), 'Use the Neon table public."New_provider".'),
    Policy("contact", (), "A provider must have a nonblank email or phone."),
    Policy("location", ("in", "from", "state", "city", *STATES),
           "Use state_code for states and city for city names."),
    Policy("resume", ("resume", "resumes", "resume_url", "resume_sections"),
           "A stored resume has a nonblank resume URL or nonempty structured resume sections."),
    Policy("rn", ("registered nurse", "registered nurses", "rn", "rns"),
           "Registered Nurse and RN identify the same credential.",
           ("RN", "REGISTERED NURSE", "REGISTERED NURSE (RN)"), "Registered Nurse (RN)"),
    Policy("lpn", ("licensed practical nurse", "lpn", "lvn", "licensed vocational nurse"),
           "Practical and vocational nursing use LPN and LVN credentials.",
           ("LPN", "LVN", "LPN/LVN", "LICENSED PRACTICAL NURSE", "LICENSED VOCATIONAL NURSE"), "LPN / LVN"),
    Policy("cna", ("certified nursing assistant", "cna"),
           "Certified Nursing Assistant and CNA identify the same credential.",
           ("CNA", "CERTIFIED NURSING ASSISTANT"), "Certified Nursing Assistant (CNA)"),
    Policy("np", ("nurse practitioner", "nurse practitioners", "np", "nps"),
           "Nurse Practitioner maps to the stored NP credential and explicit long form.",
           ("NP", "NURSE PRACTITIONER"), "Nurse Practitioner (NP)"),
    Policy("crna", ("certified registered nurse anesthetist", "nurse anesthetist", "crna"),
           "Nurse Anesthetist maps to the CRNA credential.",
           ("CRNA", "CERTIFIED REGISTERED NURSE ANESTHETIST"), "Nurse Anesthetist (CRNA)"),
)


def retrieve_policy(question):
    normalized = question.casefold().replace("é", "e")
    retrieved = []
    # Prefer a specific multiword credential over a shorter alias inside that phrase.
    role_hits = []
    for policy in POLICIES:
        if not policy.aliases:
            retrieved.append(policy)
            continue
        matches = [match for alias in policy.aliases for match in
                   re.finditer(rf"(?<!\w){re.escape(alias.casefold())}(?!\w)", normalized)]
        if policy.credentials:
            role_hits.extend((match.start(), match.end(), policy) for match in matches)
        elif matches:
            retrieved.append(policy)
    taken = []
    for start, end, policy in sorted(role_hits, key=lambda hit: (hit[0], -(hit[1] - hit[0]))):
        if not any(start < used_end and end > used_start for used_start, used_end in taken):
            taken.append((start, end))
            if policy not in retrieved:
                retrieved.append(policy)
    return tuple(retrieved)
