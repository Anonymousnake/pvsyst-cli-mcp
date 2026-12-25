"""Independent acceptance criteria for the synthetic delivery cases."""


def assert_staged_pricing(case, financials, sell_months, local_value):
    gross = [100 * .20] * sell_months + [local_value] * (24 - sell_months)
    costs = [120 / 12] * 12 + [240 / 12] * 12
    months = [f"{2031 + offset // 12}-{offset % 12 + 1:02d}" for offset in range(9, 33)]
    phases = financials["calendar_summary"]["phase_breakdown"]
    case.assertEqual(len(phases), 2)
    for phase, start, stop in ((phases[0], 0, sell_months), (phases[1], sell_months, 24)):
        case.assertEqual((phase["start_month"], phase["end_month"]),
                         (months[start], months[stop - 1]), "phase coverage")
        case.assertEqual(phase["months"], stop - start)
        case.assertAlmostEqual(phase["energy_kwh"], 100 * (stop - start), msg="phase energy")
        case.assertAlmostEqual(phase["gross_benefit"], sum(gross[start:stop]), msg="phase benefit")
        case.assertAlmostEqual(phase["effective_tariff"], gross[start] / 100, msg="phase price")
    monthly = financials["monthly_cashflow_schedule"]
    case.assertEqual([row["calendar_month"] for row in monthly], months)
    for index, row in enumerate(monthly):
        case.assertEqual(row["phase"], "Sell" if index < sell_months else "Local")
        case.assertAlmostEqual(row["energy_kwh"], 100)
        case.assertAlmostEqual(row["effective_tariff"], gross[index] / 100, msg="unit price")
        case.assertAlmostEqual(row["gross_benefit"], gross[index], msg="monthly benefit")
        case.assertAlmostEqual(row["opex"], costs[index], msg="operating cost")
        case.assertAlmostEqual(row["net_cashflow"], gross[index] - costs[index])
    annual = financials["cashflow_schedule"]
    case.assertEqual(len(annual), 2)
    for offset, row in zip((0, 12), annual):
        benefit = sum(gross[offset:offset + 12])
        expense = sum(costs[offset:offset + 12])
        case.assertAlmostEqual(row["energy_kwh"], 1200)
        case.assertAlmostEqual(row["gross_benefit"], benefit)
        case.assertAlmostEqual(row["opex"], expense)
        case.assertAlmostEqual(row["net_cashflow"], benefit - expense)
    case.assertAlmostEqual(financials["lifetime_energy_kwh"], 2400)
    case.assertAlmostEqual(financials["lifetime_gross_benefit"], sum(gross))
    case.assertAlmostEqual(financials["lifetime_opex"], sum(costs))
    case.assertAlmostEqual(financials["npv"], sum(gross) - sum(costs) - 600)


def assert_zero_bess(case, scenario, screening, daily_export_revenue, daily_avoided_cost):
    case.assertEqual(scenario["evaluation_scope"], "annual_projection", "annual evidence required")
    case.assertIn(scenario["battery_kwh"], (None, 0))
    energy = scenario["settlement"]["energy_summary"]
    case.assertEqual(energy["battery_charge_kwh"], 0)
    case.assertEqual(energy["battery_discharge_kwh"], 0)
    case.assertAlmostEqual(energy["export_revenue"], 365 * daily_export_revenue)
    case.assertAlmostEqual(energy["avoided_import_savings"], 365 * daily_avoided_cost)
    case.assertEqual(screening["recommendation"]["scope"], "screening")
    candidate = screening["best"]
    case.assertEqual(screening["candidates"], [candidate])
    case.assertEqual(candidate["strategy"], "pv_only")
    for field in ("bess_kwh", "pcs_kw", "battery_charge_kwh", "battery_discharge_kwh", "equivalent_full_cycles"):
        case.assertEqual(candidate[field], 0, field)
    benefit = 365 * (daily_export_revenue + daily_avoided_cost)
    case.assertEqual(scenario["financials"]["lifetime_opex"], 0)
    schedule = scenario["financials"]["cashflow_schedule"]
    case.assertEqual([row["year"] for row in schedule], [1, 2])
    for row in schedule:
        case.assertEqual(row["replacement_cost"], 0, "storage replacement")
        case.assertEqual(row["opex"], 0, "unexpected operating cost")
        case.assertAlmostEqual(row["net_cashflow"], benefit)
    for result in (scenario["financials"], candidate):
        case.assertAlmostEqual(result["capex_total"], 600, msg="PV capital cost")
        case.assertAlmostEqual(result["year1_gross_benefit"], benefit, msg="PV benefit")
        case.assertAlmostEqual(result["npv"], 2 * benefit - 600)
    selected = screening["recommendation"]["selected"]
    for field in ("label", "bess_kwh", "pcs_kw", "npv"):
        case.assertEqual(selected[field], candidate[field])


def assert_public_documents(case, documents):
    forbidden = {"sourcetext", "rawpayload", "rawdata", "rawtext", "credentials", "customerid", "sourcepath",
                 "apikey", "accesstoken", "authorization", "licensekey", "hostid", "sourcefile", "filename"}

    def inspect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = key.casefold().replace("_", "").replace("-", "")
                case.assertNotIn(normalized, forbidden, "restricted field")
                case.assertNotRegex(key, r"(?i)(^|[_-])(password|token|secret|path|raw)($|[_-])", "restricted field")
                inspect(key)
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)
        elif isinstance(value, str):
            case.assertNotIn("omit_sample", value.casefold(), "source material")
            case.assertNotRegex(value, r"://|[A-Za-z]:[\\/]|\\\\|\.\.[\\/]|(?<!\w)/[\w.-]+/", "source locator")

    case.assertIn("engineering/summary.json", documents)
    case.assertIn("engineering/assumptions.json", documents)
    inspect(documents)
