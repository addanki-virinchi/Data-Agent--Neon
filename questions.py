"""Recognize common data-quality questions with precise, read-only answers."""

import re


def question_scope(question):
    words = question.casefold()
    email = re.search(r"\b(?:[a-z0-9_]+_)?emails?\b", words)
    if email and re.search(r"\b(valid\w*|format\w*|malformed|missing|blank\w*|populated)\b", words):
        return "email", email[0].removesuffix("s")
    if re.search(r"\b(anomal(?:y|ies)|data quality|full scan)\b", words):
        return "full", None
    return None, None
