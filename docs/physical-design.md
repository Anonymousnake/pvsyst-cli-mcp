# Physical design and routed losses

Start with `dry_run=true` and `verbose=true`. The examples use test equipment. Supply the actual component names, ratings, coordinates and weather pair. Local coordinates are east, north and up in metres.

## Ground placement

`pvsyst_simulate_design.spec.placement` accepts a site polygon or rectangle, setbacks, roads, exclusions, terrain points, fixed or tracking alternatives and rated electrical limits. It requires a new grid design with readable PAN and OND files. The planner searches up to 32 combinations of geometry and string length. It ranks complete strings against requested capacity, or maximizes installed capacity if no target is given. A `geometry_ready` candidate has passed the geometry stage. The selected candidate must also conserve module inventory, connected strings and physical ports through network sizing. This workflow uses one orientation with equal loading of all MPPTs, one module type and one inverter type. Use an explicit `network` for surveyed string locks.

`design_facts.placement.inventory` connects tables, modules, strings, inverters and MPPTs to native subarrays. `asset_summary` carries counts and hashes. An optional `dc_routing` estimates one-way paths from terminal positions, breakout and the declared lead allowance. Routes exceeding the length bound or crossing protected areas are rejected. Confirm actual installation paths before construction.

## Rooftop planning

`pvsyst_run_house_task.spec.physical_layout` requires an authored mesh, existing weather and a new project in the supported northern-hemisphere house workflow. Declare building IDs, roof meshes with elevations, corridors, exclusions, mounting and electrical limits. The planner owns orientation, devices, tables and string order. It samples shade from obstacles and buildings, prefers compatible strings and checks saved cell assignments. A string can span adjacent tables. Cross-building connections require explicit permission. Check proposed inverter positions, terminal runs and unconfirmed assumptions. Supply `confirm=true` and `dry_run=false` to execute.

Optional `roof_evidence.conductor` applies direct string resistance to a synthesized layout. It requires readable PAN STC data, complete polarity endpoints and no intermediate combiner. Set `include_series_links` to count inter-module connections. Both pole lengths are included once. For equal currents the equivalent per-subarray resistance is the sum of string resistances divided by the square of the parallel count. The native main array, subarray and circuit are read back. Omitting this option keeps the length as a BOM estimate.

```json
{"reference":"Cable survey 4", "metal":"Copper", "section_mm2":6, "conductor_c":45, "include_series_links":false}
```

## Radial network

Supply `spec.routed_network` alongside a `network` with named endpoints. Specify each length, polyline or straight-line estimate. Each DC branch and shared combiner feeder is counted once. AC assumes balanced three-phase operation at fixed voltage with explicit P and Q. Transformers and MV losses remain engineering estimates. Only an identifiable equivalent DC resistance or uniform compatible LV inverter branch can be applied to the native model. Check `design_facts.routing_summary.projection` and native loss readback. `require_complete` requires both DC and AC connectivity. Missing sections leave the combined total null. Never subtract these reference-point watt losses from annual energy.

The routing example uses four 10 A strings, one shared 20 A feeder and a 30 kW AC reference. DC losses are 60 W in the branches and 80 W in the feeder. At 40 A the equivalent resistance is 87.500 mΩ. LV loss is 60.613 W at the documented voltage and resistivity. The fixture uses a 440 W PAN and 50 kW OND with declared connector and current ratings.

## Complete request examples

<details><summary>Ground</summary>

```json
{
  "name": "pvsyst_simulate_design",
  "arguments": {
    "spec": {
      "new_project": "V70ground.PRJ",
      "year": 1990,
      "target_dc_kw": 35.2,
      "module": {
        "file_name": "Lab_440W_Bifi.PAN"
      },
      "inverter": {
        "file_name": "Placement_50kW.OND"
      },
      "weather": {
        "mode": "existing",
        "sit_name": "Geneva_MN90.SIT",
        "met_name": "Geneva_MN90_SYN.MET"
      },
      "placement": {
        "reference": "Independent synthetic survey and equipment operating limits",
        "site_polygon": [
          [
            0,
            0
          ],
          [
            53,
            0
          ],
          [
            53,
            32
          ],
          [
            40,
            32
          ],
          [
            40,
            46
          ],
          [
            0,
            46
          ]
        ],
        "setback_m": 1,
        "min_aisle_m": 2,
        "roads": [
          [
            [
              48,
              0
            ],
            [
              50,
              0
            ],
            [
              50,
              32
            ],
            [
              48,
              32
            ]
          ]
        ],
        "exclusion_zones": [
          [
            [
              35,
              34
            ],
            [
              39,
              34
            ],
            [
              39,
              40
            ],
            [
              35,
              40
            ]
          ]
        ],
        "candidates": [
          {
            "id": "F6",
            "kind": "fixed",
            "pitch_m": 6,
            "tilt_deg": 20,
            "azimuth_deg": 0,
            "module_rows": 1,
            "max_table_columns": 20,
            "ground_clearance_m": 0.75
          },
          {
            "id": "F8",
            "kind": "fixed",
            "gcr": 0.28,
            "tilt_deg": 25,
            "azimuth_deg": 0,
            "module_rows": 1,
            "max_table_columns": 20,
            "ground_clearance_m": 0.75
          }
        ],
        "electrical": {
          "modules_per_string": [
            20,
            10
          ],
          "inverter_count": 1,
          "max_strings_per_mppt": 2,
          "mppt_max_operating_current_a": 40,
          "mppt_max_short_circuit_current_a": 45,
          "voltage_standard": "IEC",
          "min_ambient_c": -10,
          "min_operating_c": 0,
          "max_operating_c": 65,
          "min_dc_ac_ratio": 0.65,
          "max_dc_ac_ratio": 1.2,
          "beta_voc_pct_per_c": -0.3,
          "beta_vmp_pct_per_c": -0.32,
          "alpha_isc_pct_per_c": 0.05,
          "rating_reference": "Fixture whose positive OND IDCMax is 100 A and two equal 2-input MPPTs"
        },
        "target_tolerance_pct": 0.1,
        "dc_routing": {
          "reference": "Estimated local strings and verified station coordinates",
          "inverter_terminals": [
            [
              14,
              3,
              1
            ]
          ],
          "metal": "Copper",
          "section_mm2": 6,
          "conductor_c": 50,
          "max_run_m": 80,
          "terminal_lead_m": 2
        }
      }
    },
    "dry_run": true,
    "verbose": true
  }
}
```

</details>

<details><summary>Roof with locked strings</summary>

```json
{
  "name": "pvsyst_run_house_task",
  "arguments": {
    "spec": {
      "new_project": "V70roof.PRJ",
      "variant_name": "Spatial across tables",
      "year": 1990,
      "site_name": "Geneva_MN90.SIT",
      "met_name": "Geneva_MN90_SYN.MET",
      "report_pdf": false,
      "pan_name": "Generic_Mono_440W_Half.PAN",
      "ond_name": "Generic_12kW_2MPPT.OND",
      "module_geometry": {
        "model_name": "Mono 440 Wp Twin 144 half-cells",
        "nom_power_wp": 440.0,
        "width_m": 1.052,
        "length_m": 2.115,
        "geometry_depth_m": 0.035
      },
      "house": {
        "kind": "mesh",
        "meshes": [
          {
            "name": "RoofA",
            "vertices": [
              [
                0,
                0,
                4
              ],
              [
                16,
                0,
                4
              ],
              [
                16,
                3.2,
                4
              ],
              [
                0,
                3.2,
                4
              ]
            ],
            "triangles": [
              [
                0,
                1,
                2
              ],
              [
                0,
                2,
                3
              ]
            ]
          },
          {
            "name": "RoofB",
            "vertices": [
              [
                19,
                1,
                8
              ],
              [
                37,
                1,
                8
              ],
              [
                37,
                8.5,
                8
              ],
              [
                19,
                8.5,
                8
              ]
            ],
            "triangles": [
              [
                0,
                1,
                2
              ],
              [
                0,
                2,
                3
              ]
            ]
          }
        ]
      },
      "obstacles": [
        {
          "kind": "wall",
          "name": "ParapetA",
          "start_m": [
            0,
            -0.36,
            4
          ],
          "end_m": [
            16,
            -0.36,
            4
          ],
          "thickness_m": 0.12,
          "height_m": 0.7
        }
      ],
      "roof_evidence": {
        "geometry_basis": "synthetic",
        "geometry_level": "finite_3d",
        "local_elevation_datum": "Example site ENU (metres)",
        "sources": [
          {
            "subject": "roof_geometry",
            "basis": "synthetic",
            "reference": "Spatial example: authored roof survey substitute"
          }
        ]
      },
      "physical_layout": {
        "modules_per_string": 12,
        "target_strings": 2,
        "max_dc_kw": 10.56,
        "max_ac_kw": 12,
        "roofs": [
          {
            "building_id": "A",
            "roof_mesh": "RoofA",
            "setback_m": 0.2,
            "obstacle_clearance_m": 0.25,
            "access_corridors": [
              [
                [
                  7.15,
                  -0.2
                ],
                [
                  7.85,
                  -0.2
                ],
                [
                  7.85,
                  3.4
                ],
                [
                  7.15,
                  3.4
                ]
              ]
            ]
          },
          {
            "building_id": "B",
            "roof_mesh": "RoofB",
            "setback_m": 0.25,
            "mount": "flat_tilted",
            "tilt_deg": 12,
            "azimuth_deg": 15,
            "pitch_m": 3.2,
            "exclusion_zones": [
              [
                [
                  35.5,
                  6.1
                ],
                [
                  37.2,
                  6.1
                ],
                [
                  37.2,
                  8.6
                ],
                [
                  35.5,
                  8.6
                ]
              ]
            ]
          }
        ],
        "inverters": [
          {
            "id": "INV-A",
            "body_size_m": [
              0.6,
              0.3,
              0.7
            ],
            "max_strings": 2,
            "max_dc_kw": 10.56,
            "nominal_ac_kw": 12,
            "ports": [
              {
                "id": "MPPT-1",
                "exact_strings": 1,
                "max_strings": 1,
                "building_ids": [
                  "A"
                ]
              },
              {
                "id": "MPPT-2",
                "exact_strings": 1,
                "max_strings": 1,
                "building_ids": [
                  "B"
                ],
                "negative_offset_enu_m": [
                  0,
                  0,
                  0.05
                ],
                "positive_offset_enu_m": [
                  0,
                  0,
                  0.15
                ]
              }
            ],
            "candidates": [
              {
                "id": "north-wall",
                "position_enu_m": [
                  16.5,
                  3,
                  2.4
                ],
                "available_size_m": [
                  1,
                  1,
                  1
                ]
              },
              {
                "id": "far-wall",
                "position_enu_m": [
                  42,
                  8,
                  2.4
                ],
                "available_size_m": [
                  1,
                  1,
                  1
                ]
              }
            ],
            "locked_location_id": "north-wall"
          }
        ],
        "locked_strings": [
          {
            "id": "A-LOCKED",
            "module_ids": [
              "M-5e5359e5038d028af581a72b",
              "M-a0c61f397bf5fcc2b26b755a",
              "M-e0aa930211a678e6911918e4",
              "M-febbe780663e047a1ec916fc",
              "M-a84a6bab948cf9bd8eb6ce4d",
              "M-23a7c070de33e8484992e2a0",
              "M-c16b7dfe9c6b720ab3b3269b",
              "M-90047f76e83c55e69ccfccec",
              "M-6d28e1a59e51b63f6945dc94",
              "M-4e5c90c96f9e76a6d10c3bee",
              "M-969ae10481f67ea995dba492",
              "M-4730b7c7fc3faa4cf437f2af"
            ],
            "inverter_id": "INV-A",
            "port_id": "MPPT-1",
            "negative_via_enu_m": [
              [
                15.1,
                2.2,
                4.15
              ],
              [
                15.1,
                2.2,
                2.4
              ]
            ],
            "positive_via_enu_m": [
              [
                15.1,
                2.4,
                4.15
              ],
              [
                15.1,
                2.4,
                2.4
              ]
            ]
          }
        ]
      }
    },
    "dry_run": true,
    "verbose": true
  }
}
```

</details>

<details><summary>Feeder and LV</summary>

```json
{
  "name": "pvsyst_simulate_design",
  "arguments": {
    "spec": {
      "new_project": "Route70.PRJ",
      "year": 1990,
      "target_dc_kw": 35.2,
      "module": {
        "file_name": "Lab_440W_Bifi.PAN"
      },
      "inverter": {
        "file_name": "Placement_50kW.OND"
      },
      "weather": {
        "mode": "existing",
        "sit_name": "Geneva_MN90.SIT",
        "met_name": "Geneva_MN90_SYN.MET"
      },
      "scope": "ground_sheds",
      "purpose": "new_design",
      "sizing_mode": "strict",
      "azimuth": 0,
      "ground_layout": {
        "model_mode": "3d",
        "site_polygon": [
          [
            0.0,
            0.0
          ],
          [
            53.0,
            0.0
          ],
          [
            53.0,
            32.0
          ],
          [
            40.0,
            32.0
          ],
          [
            40.0,
            46.0
          ],
          [
            0.0,
            46.0
          ]
        ],
        "exclusion_zones": [
          [
            [
              35,
              34
            ],
            [
              39,
              34
            ],
            [
              39,
              40
            ],
            [
              35,
              40
            ]
          ],
          [
            [
              48,
              0
            ],
            [
              50,
              0
            ],
            [
              50,
              32
            ],
            [
              48,
              32
            ]
          ],
          [
            [
              44.835,
              0.9950001058248991
            ],
            [
              46.969,
              0.9950001058248991
            ],
            [
              46.969,
              2.936342
            ],
            [
              44.835,
              2.936342
            ]
          ],
          [
            [
              49.995,
              0.9950001058248991
            ],
            [
              51.05700000000001,
              0.9950001058248991
            ],
            [
              51.05700000000001,
              2.936342
            ],
            [
              49.995,
              2.936342
            ]
          ],
          [
            [
              44.835,
              8.6057141058249
            ],
            [
              46.969,
              8.6057141058249
            ],
            [
              46.969,
              10.547056000000001
            ],
            [
              44.835,
              10.547056000000001
            ]
          ],
          [
            [
              49.995,
              8.6057141058249
            ],
            [
              51.05700000000001,
              8.6057141058249
            ],
            [
              51.05700000000001,
              10.547056000000001
            ],
            [
              49.995,
              10.547056000000001
            ]
          ],
          [
            [
              0.995,
              16.2164281058249
            ],
            [
              22.425,
              16.2164281058249
            ],
            [
              22.425,
              18.15777
            ],
            [
              0.995,
              18.15777
            ]
          ],
          [
            [
              22.915000000000003,
              16.2164281058249
            ],
            [
              44.345000000000006,
              16.2164281058249
            ],
            [
              44.345000000000006,
              18.15777
            ],
            [
              22.915000000000003,
              18.15777
            ]
          ],
          [
            [
              44.835,
              16.2164281058249
            ],
            [
              46.969,
              16.2164281058249
            ],
            [
              46.969,
              18.15777
            ],
            [
              44.835,
              18.15777
            ]
          ],
          [
            [
              49.995,
              16.2164281058249
            ],
            [
              51.05700000000001,
              16.2164281058249
            ],
            [
              51.05700000000001,
              18.15777
            ],
            [
              49.995,
              18.15777
            ]
          ],
          [
            [
              0.995,
              23.8271431058249
            ],
            [
              22.425,
              23.8271431058249
            ],
            [
              22.425,
              25.768485
            ],
            [
              0.995,
              25.768485
            ]
          ],
          [
            [
              22.915000000000003,
              23.8271431058249
            ],
            [
              44.345000000000006,
              23.8271431058249
            ],
            [
              44.345000000000006,
              25.768485
            ],
            [
              22.915000000000003,
              25.768485
            ]
          ],
          [
            [
              44.835,
              23.8271431058249
            ],
            [
              46.969,
              23.8271431058249
            ],
            [
              46.969,
              25.768485
            ],
            [
              44.835,
              25.768485
            ]
          ],
          [
            [
              49.995,
              23.8271431058249
            ],
            [
              51.05700000000001,
              23.8271431058249
            ],
            [
              51.05700000000001,
              25.768485
            ],
            [
              49.995,
              25.768485
            ]
          ],
          [
            [
              0.995,
              31.437857105824897
            ],
            [
              22.425,
              31.437857105824897
            ],
            [
              22.425,
              33.379199
            ],
            [
              0.995,
              33.379199
            ]
          ],
          [
            [
              22.915000000000003,
              31.437857105824897
            ],
            [
              38.985,
              31.437857105824897
            ],
            [
              38.985,
              33.379199
            ],
            [
              22.915000000000003,
              33.379199
            ]
          ],
          [
            [
              0.995,
              39.0485711058249
            ],
            [
              22.425,
              39.0485711058249
            ],
            [
              22.425,
              40.989913
            ],
            [
              0.995,
              40.989913
            ]
          ],
          [
            [
              22.915000000000003,
              39.0485711058249
            ],
            [
              34.697,
              39.0485711058249
            ],
            [
              34.697,
              40.989913
            ],
            [
              22.915000000000003,
              40.989913
            ]
          ]
        ],
        "pitch_m": 7.610714285714284,
        "module_rows": 1,
        "module_columns": 20,
        "shed_count": 2,
        "module_orientation": "portrait",
        "setback_m": 1,
        "ground_clearance_m": 0.75,
        "spacing_x_m": 0.02,
        "spacing_y_m": 0.02,
        "max_table_columns": 20,
        "electrical_shading": "linear"
      },
      "network": {
        "zones": [
          {
            "id": "Placement",
            "orientation_id": 1,
            "module_count": 80,
            "available_slots": 80,
            "string_count": 4,
            "strings": [
              {
                "id": "S000001",
                "modules_per_string": 20,
                "combiner_id": "C1"
              },
              {
                "id": "S000002",
                "modules_per_string": 20,
                "combiner_id": "C1"
              },
              {
                "id": "S000003",
                "modules_per_string": 20,
                "inverter_id": "INV001",
                "mppt": 2
              },
              {
                "id": "S000004",
                "modules_per_string": 20,
                "inverter_id": "INV001",
                "mppt": 2
              }
            ]
          }
        ],
        "inverters": [
          {
            "id": "INV001",
            "required": true
          }
        ],
        "search_limit": 250000,
        "mppt_max_operating_current_a": 40,
        "mppt_max_short_circuit_current_a": 45,
        "rating_reference": "Fixture whose positive OND IDCMax is 100 A and two equal 2-input MPPTs",
        "combiners": [
          {
            "id": "C1",
            "inverter_id": "INV001",
            "mppt": 1,
            "max_inputs": 2,
            "max_voltage_v": 1500,
            "max_operating_current_a": 40,
            "max_short_circuit_current_a": 45
          }
        ]
      },
      "auto_sizing": {
        "voltage_standard": "IEC",
        "min_ambient_c": -10,
        "min_operating_c": 0,
        "max_operating_c": 65,
        "min_dc_ac_ratio": 0.65,
        "max_dc_ac_ratio": 1.2,
        "capacity_tolerance_pct": 0.1,
        "beta_vmp_pct_per_c": -0.32,
        "alpha_isc_pct_per_c": 0.05,
        "beta_voc_pct_per_c": -0.3
      },
      "tilt": 25,
      "routed_network": {
        "reference": "Single combiner integration, circuit at 10 A and LV feed 30 kW",
        "cables": [
          {
            "kind": "dc_string",
            "id": "dc0",
            "source": {
              "kind": "string",
              "id": "S000001"
            },
            "target": {
              "kind": "combiner",
              "id": "C1"
            },
            "metal": "Copper",
            "conductor_c": 20,
            "section_mm2": 6,
            "one_way_m": 10,
            "resistance_ohm_per_km_20": 3,
            "dc_current_a": 10
          },
          {
            "kind": "dc_string",
            "id": "dc1",
            "source": {
              "kind": "string",
              "id": "S000002"
            },
            "target": {
              "kind": "combiner",
              "id": "C1"
            },
            "metal": "Copper",
            "conductor_c": 20,
            "section_mm2": 6,
            "one_way_m": 20,
            "resistance_ohm_per_km_20": 3,
            "dc_current_a": 10
          },
          {
            "kind": "dc_string",
            "id": "dc2",
            "source": {
              "kind": "string",
              "id": "S000003"
            },
            "target": {
              "kind": "mppt",
              "id": "INV001",
              "mppt": 2
            },
            "metal": "Copper",
            "conductor_c": 20,
            "section_mm2": 6,
            "one_way_m": 30,
            "resistance_ohm_per_km_20": 3,
            "dc_current_a": 10
          },
          {
            "kind": "dc_string",
            "id": "dc3",
            "source": {
              "kind": "string",
              "id": "S000004"
            },
            "target": {
              "kind": "mppt",
              "id": "INV001",
              "mppt": 2
            },
            "metal": "Copper",
            "conductor_c": 20,
            "section_mm2": 6,
            "one_way_m": 40,
            "resistance_ohm_per_km_20": 3,
            "dc_current_a": 10
          },
          {
            "kind": "dc_feeder",
            "id": "C1-feed",
            "source": {
              "kind": "combiner",
              "id": "C1"
            },
            "target": {
              "kind": "mppt",
              "id": "INV001",
              "mppt": 1
            },
            "metal": "Copper",
            "conductor_c": 20,
            "one_way_m": 50,
            "section_mm2": 10,
            "resistance_ohm_per_km_20": 2
          },
          {
            "kind": "lv_ac",
            "id": "AC1",
            "source": {
              "kind": "inverter_ac",
              "id": "INV001"
            },
            "target": {
              "kind": "grid",
              "id": "G"
            },
            "metal": "Copper",
            "conductor_c": 20,
            "section_mm2": 16,
            "one_way_m": 10,
            "voltage_v": 400
          }
        ],
        "ac_sources": [
          {
            "inverter_id": "INV001",
            "active_kw": 30
          }
        ],
        "native_ac_basis": {
          "voltage_v": 400,
          "rho_ohm_mm2_m": 0.017241,
          "reference": "Integration test reference resistance, 20 C"
        },
        "require_complete": true
      }
    },
    "dry_run": true,
    "verbose": true
  }
}
```

</details>
