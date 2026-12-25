"""Compare public evidence records to literal expectations, without parsing the documents."""
from hashlib import sha256


def assert_readings(case, records, expected):
    for field, reading in expected.items():
        case.assertIn(field, records)
        record = records[field]
        case.assertEqual((record["value"], record["unit"]), reading, field)


def resolved_facts(case, report, sources):
    digests = {source["id"]: sha256(source["text"].encode()).hexdigest() for source in sources}
    case.assertCountEqual([(source["id"], source["sha256"]) for source in report["sources"]], digests.items())
    facts = {fact["id"]: fact for fact in report["facts"]}
    case.assertEqual(len(facts), len(report["facts"]))
    for fact in facts.values():
        if fact["status"] == "derived":
            case.assertIsNone(fact["source"])
            continue
        origin = fact["source"]
        case.assertIsInstance(origin, dict, fact["field"])
        case.assertIn(origin.get("source_id"), digests, fact["field"])
        case.assertEqual(origin.get("sha256"), digests[origin["source_id"]], fact["field"])
    resolved = {}
    for field, reference in report["resolved"].items():
        case.assertIn(reference, facts, field)
        fact = facts[reference]
        case.assertEqual(fact["field"], field)
        if fact["source"] is not None:
            case.assertEqual(fact["status"], fact["source"]["kind"], field)
        resolved[field] = fact
    return resolved
