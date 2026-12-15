"""Revenue and spot-market assumptions accepted by the engineering adapter."""
from ._revenue_stacking import validate_revenue_stacking_config, validate_spot_price_config

__all__ = ["validate_revenue_stacking_config", "validate_spot_price_config"]
