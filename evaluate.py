"""Score quality findings against the local synthetic fixture's answer key."""

import json
import sys

import psycopg

from local_db import PROJECT_DIR, database_error, local_database_settings, split_table
from quality_checks import ISSUES, run_checks


def issue_signature(kind, columns, keys):
    return kind, tuple(sorted(columns)), tuple(sorted(json.dumps(key, sort_keys=True) for key in keys))


def score_report(report, answer_key):
    if report["table"] != answer_key["table"] or report["row_count"] != answer_key["row_count"]:
        raise ValueError("The selected table and row count must match the synthetic answer key.")
    expected = {
        issue_signature(issue["type"], issue.get("columns", ()), issue["row_keys"])
        for issue in answer_key["issues"]
    }
    actual = {
        issue_signature(finding["type"], finding["columns"], keys)
        for finding in report["findings"]
        for keys in finding["matches"]
    }
    return expected & actual, actual - expected, expected - actual


def print_scores(label, true_positives, false_positives, false_negatives):
    tp, fp, fn = len(true_positives), len(false_positives), len(false_negatives)
    precision = f"{tp / (tp + fp):.1%}" if tp + fp else "n/a"
    recall = f"{tp / (tp + fn):.1%}" if tp + fn else "n/a"
    print(f"{label:<18} {tp:>3} {fp:>3} {fn:>3} {precision:>10} {recall:>10}")


def main():
    try:
        url, table = local_database_settings()
        path = PROJECT_DIR / "seed_answer_key.json"
        answer_key = json.loads(path.read_text(encoding="utf-8"))
        if ".".join(split_table(table)) != answer_key["table"]:
            raise ValueError("LOCAL_TABLE_NAME must match seed_answer_key.json for evaluation.")
        report = run_checks(url, table, collect_matches=True)
        matched, unexpected, missed = score_report(report, answer_key)
    except psycopg.Error as error:
        print(database_error(error), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1

    print(f"{report['table']} ({report['row_count']:,} rows)")
    print(f"{'Check':<18} {'TP':>3} {'FP':>3} {'FN':>3} {'Precision':>10} {'Recall':>10}")
    for kind in ISSUES:
        print_scores(kind, *({entry for entry in group if entry[0] == kind}
                             for group in (matched, unexpected, missed)))
    print_scores("Overall", matched, unexpected, missed)
    for note in report["skipped"]:
        print(note)
    for label, differences in (("Unexpected", unexpected), ("Missed", missed)):
        for kind, columns, keys in sorted(differences):
            print(f"{label} {kind} ({', '.join(columns) or 'non-key columns'}) on {', '.join(keys)}")
    return int(bool(unexpected or missed))


if __name__ == "__main__":
    sys.exit(main())
