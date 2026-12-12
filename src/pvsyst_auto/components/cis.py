"""Diagnostic-only CIS fitting at the declared reference temperature."""
import re
from pvsyst_auto.components._physics_calib import calibrate_low_light_200_rserie
from pvsyst_auto.components._single_diode_matrix import evaluate_single_diode_matrix
from pvsyst_auto.validation import pos_finite as _pos_finite


class CISSynthesisBlocked(ValueError):
    def __init__(self, diagnostics):
        super().__init__("CIS/CIGS synthesis requires a validated technology-specific model. "
                         "Provide an existing mtCIS PAN and a full explicit electrical envelope for design.")
        self.diagnostics = diagnostics


def _diagnose_cis_fit(*, pnom, voc, isc, vmp, imp, n_cells_s, low_light_target, temperature_coefficients):
    """Evaluate an exploratory fit at 25 C without applying a silicon temperature model."""
    from pvsyst_auto.components.single_diode import _int_range, derive_single_diode_parameters
    pnom = _pos_finite(pnom, "PNom")
    voc, isc, vmp, imp = (_pos_finite(v, key) for v, key in ((voc, "Voc"), (isc, "ISC"), (vmp, "Vmp"), (imp, "Imp")))
    if not (vmp < voc and imp < isc):
        raise ValueError("Require Vmp < Voc and Imp < ISC at STC")
    target = None if low_light_target is None else float(low_light_target)
    if target is not None and (isinstance(low_light_target, bool) or not -15 <= target <= 5):
        raise ValueError("low_light_200_rel_eff_pct must be a finite number in [-15, +5] %")
    reference = dict(pmp_w=pnom, voc_v=voc, isc_a=isc, vmp_v=vmp, imp_a=imp)
    unmet = ["CIS/CIGS temperature response has not been validated against the declared coefficients.",
             "The exploratory fit is not a qualified native PAN model."]
    stc = {"reference": reference, "nameplate_mpp_delta_w": round(vmp * imp - pnom, 6), "residual": None}
    low_light = {"g_wm2": 200, "t_cell_c": 25, "target_rel_eff_pct": target,
                 "simulated_rel_eff_pct": None, "residual_percentage_points": None}
    missing_coefficients = [name for name, value in temperature_coefficients.items() if value is None]
    if missing_coefficients:
        unmet.append("Supply model-specific temperature coefficients: " + ", ".join(missing_coefficients))
    if target is None:
        unmet.append("No 200 W/m2 relative-efficiency target was supplied.")
    if n_cells_s is None:
        unmet.append("Declare NCelS to evaluate the model STC and low-irradiance residuals.")
    else:
        n_cells_s = _int_range(n_cells_s, "NCelS", 1, 500)
        diode = derive_single_diode_parameters(voc=voc, isc=isc, vmp=vmp, imp=imp, n_cells_s=n_cells_s)
        if target is not None:
            try:
                low_fit = calibrate_low_light_200_rserie(
                    target_rel_eff_200_pct=target, voc=voc, isc=isc, vmp=vmp, imp=imp, n_cells_s=n_cells_s,
                    r_sh=diode["RShunt"], rp_0=diode["Rp_0"], rp_exp=diode["Rp_Exp"], mu_isc_a_per_c=0.0,
                )
            except ValueError as exc:
                # The native fitter reports its nearest achievable value in the rejection message.
                unmet.append(str(exc))
                match = re.search(r"closest achievable: ([+-]?\d+\.\d+)%, residual ([+-]?\d+\.\d+) pp", str(exc))
                if match:
                    closest, residual = map(float, match.groups())
                    low_light["fit_rejection"] = {"closest_rel_eff_pct": closest, "residual_percentage_points": residual}
            else:
                if low_fit is not None:
                    diode.update(Gamma=low_fit["Gamma"], RSerie=low_fit["RSerie"])
        data = evaluate_single_diode_matrix(
            isc_ref=isc, voc_ref=voc, rs=diode["RSerie"], rsh=diode["RShunt"], gamma=diode["Gamma"],
            mu_isc_a_per_c=0.0, mu_gamma=0.0, ncels=n_cells_s, rp_0=diode["Rp_0"], rp_exp=diode["Rp_Exp"],
            conditions=[(1000, 25), (200, 25)],
        )
        stc_point, low_point = data["points"]
        stc["simulated"] = {key: stc_point[key] for key in reference}
        stc["residual"] = {key: round(stc_point[key] - value, 6) for key, value in reference.items()}
        stc["power_residual_pct"] = round(100 * stc["residual"]["pmp_w"] / pnom, 6)
        if stc_point["pmp_w"] > 0:
            simulated = 100 * (low_point["pmp_w"] / (0.2 * stc_point["pmp_w"]) - 1)
            low_light["simulated_rel_eff_pct"] = round(simulated, 6)
            if target is not None:
                low_light["residual_percentage_points"] = round(simulated - target, 6)
    return {"technol": "mtCIS", "status": "diagnostic_only", "n_cells_s": n_cells_s, "stc": stc,
            "low_light_200": low_light, "declared_temperature_coefficients": temperature_coefficients,
            "unmet_conditions": unmet}
