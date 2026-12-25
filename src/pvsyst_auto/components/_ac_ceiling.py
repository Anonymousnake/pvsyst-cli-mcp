"""Bind supplied per-converter DC input and pre-limit net active output in watts."""

from .editor import MAIN_CURVE, checked_points, curve_inventory, replace_curves
from pvsyst_auto.pvobject import objects, replace_value


def bind_input_output_curve(text, meta, supplied, *, wake, maximum_kw):
    if meta["three_voltage"]:
        raise ValueError("Supply a single-voltage OND for input_output_points_w")
    points = checked_points(supplied)
    if points[0] != [wake, 0] or round(wake, 2) != wake:
        raise ValueError("Require W/W points starting at the exact PSeuil with zero output")
    if any(power <= previous[1] or power > dc for previous, (dc, power) in zip(points, points[1:])):
        raise ValueError("Net active output must increase and cannot exceed DC input")
    if points[-1][1] < maximum_kw * 1000:
        raise ValueError("Supply the pre-limit curve through PMaxOUT; cannot extrapolate the active ceiling")
    updated = replace_curves("OND", text, {MAIN_CURVE: points}, use_file_curve=True)
    converter, = (block for block in objects(updated) if block.path == "Converter")
    peak_input, _ = max(points, key=lambda pair: pair[1] / pair[0])
    index, _ = converter.one("PInEffMax")
    lines = updated.splitlines(keepends=True)
    lines[index] = replace_value(lines[index], f"{peak_input:.3f}")
    updated = "".join(lines)
    inventory = curve_inventory("OND", updated)
    control = inventory["control"]
    curve, = inventory["items"]
    if control["errors"] or control["source"] != "file" or curve["errors"] or curve["points"] != points:
        raise ValueError("Native OND file curve differs from supplied input_output_points_w")
    return updated, dict(meta, flags=control["flags"], curve_points=len(points), curve_basis=(
        "User-supplied pre-limit W/W points; native interpolation, startup and active-power compliance "
        "are not certified. Verify each run's EOutInv against the documented active ceiling."))
