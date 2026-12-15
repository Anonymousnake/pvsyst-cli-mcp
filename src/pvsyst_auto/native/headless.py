"""Compatibility interface for existing Python consumers of native/headless."""
from pvsyst_auto.scene.native_records import (
    assemble_variant, build_module_layout, build_pvshading, strip_result_cache, verify_generated,
)
from pvsyst_auto.scene import native_records as _records
from pvsyst_auto.workflows.scene_import import import_house_pv_scene_native


def __getattr__(name):
    return getattr(_records, name)
