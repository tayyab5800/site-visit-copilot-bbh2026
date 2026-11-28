from typing import Any
from uuid import NAMESPACE_DNS, uuid5


def _uid(key: str) -> str:
    return str(uuid5(NAMESPACE_DNS, f"site-visit-copilot.custom-checklist.v1.{key}"))


def build_second_checklist() -> dict[str, Any]:
    """Build a second original checklist strictly following Reonic's checklist.types.ts schema."""
    existing_solar_id = _uid("item.existing_solar")
    existing_solar_yes_id = _uid("part.existing_solar.yes")

    return {
        "name": "Residential Energy Upgrade Survey (Custom v1)",
        "type": "h360Offer",
        "blocks": [
            {
                "name": "Solar & Roof Assessment",
                "textColor": "#ffffff",
                "backgroundColor": "#1e3a5f",
                "segments": [
                    {
                        "name": "Customer Goals & Schedule",
                        "textColor": "#0f172a",
                        "backgroundColor": "#e2e8f0",
                        "items": [
                            {
                                "id": _uid("title.overview"),
                                "type": "Title",
                                "title": "Project Overview",
                            },
                            {
                                "id": _uid("desc.overview"),
                                "type": "Description",
                                "title": "Survey notes",
                                "description": "Capture customer preferences, building envelope details, electrical readiness, and heat pump constraints.",
                            },
                            {
                                "id": _uid("item.pv_size"),
                                "type": "Radio",
                                "title": "Target solar capacity",
                                "description": "Desired PV array output in kWp.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.pv_size.lt6"), "text": "Under 6 kWp"},
                                    {"id": _uid("part.pv_size.6_10"), "text": "6-10 kWp"},
                                    {"id": _uid("part.pv_size.10_15"), "text": "10-15 kWp"},
                                    {"id": _uid("part.pv_size.max"), "text": "Maximum roof coverage"},
                                ],
                            },
                            {
                                "id": _uid("item.hems"),
                                "type": "Radio",
                                "title": "Home energy management controller",
                                "description": "Whether the customer wants smart load/PV management.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.hems.yes"), "text": "Wanted"},
                                    {"id": _uid("part.hems.no"), "text": "Not wanted"},
                                ],
                            },
                            {
                                "id": _uid("item.schedule"),
                                "type": "Radio",
                                "title": "Preferred installation window",
                                "description": "Target implementation timeframe.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.schedule.now"), "text": "Immediately"},
                                    {"id": _uid("part.schedule.3m"), "text": "Within 3 months"},
                                    {"id": _uid("part.schedule.4_6m"), "text": "In 4-6 months"},
                                    {"id": _uid("part.schedule.gt6m"), "text": "More than 6 months"},
                                ],
                            },
                            {
                                "id": _uid("item.competing"),
                                "type": "Radio",
                                "title": "Other installer quotes already collected?",
                                "description": "Whether the homeowner already holds a competing quote.",
                                "required": False,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.competing.yes"), "text": "Yes"},
                                    {"id": _uid("part.competing.no"), "text": "No"},
                                ],
                            },
                            {
                                "id": _uid("item.wishes"),
                                "type": "Freetext",
                                "title": "Special homeowner requests",
                                "description": "Battery, backup power, wallbox, or tariff constraints.",
                                "required": False,
                                "rows": 3,
                                "isSingleLine": False,
                            },
                        ],
                    },
                    {
                        "name": "Building Envelope & Roof",
                        "textColor": "#0f172a",
                        "backgroundColor": "#e2e8f0",
                        "items": [
                            {
                                "id": _uid("item.monument"),
                                "type": "Radio",
                                "title": "Historic monument / preservation status",
                                "description": "Whether monument protection applies to the property.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.monument.yes"), "text": "Yes"},
                                    {"id": _uid("part.monument.no"), "text": "No"},
                                ],
                            },
                            {
                                "id": _uid("item.scaffold"),
                                "type": "Radio",
                                "title": "Facade scaffolding feasibility",
                                "description": "Can standard facade scaffolding be erected along eaves?",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.scaffold.yes"), "text": "Possible"},
                                    {"id": _uid("part.scaffold.no"), "text": "Not possible"},
                                ],
                            },
                            {
                                "id": _uid("item.roof_profile"),
                                "type": "Radio",
                                "title": "Roof covering profile",
                                "description": "Main roof tile or cladding profile.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.roof.beaver"), "text": "Beaver tail clay"},
                                    {"id": _uid("part.roof.flat"), "text": "Flat interlocking tile"},
                                    {"id": _uid("part.roof.pantile"), "text": "Pantile"},
                                    {"id": _uid("part.roof.frankfurt"), "text": "Frankfurt concrete pan"},
                                    {"id": _uid("part.roof.other"), "text": "Other / corrugated"},
                                ],
                            },
                            {
                                "id": _uid("item.roof_angle"),
                                "type": "Freetext",
                                "title": "Measured roof inclination",
                                "description": "Roof pitch in degrees.",
                                "required": True,
                                "rows": 1,
                                "isSingleLine": True,
                            },
                            {
                                "id": _uid("item.roof_photos"),
                                "type": "Image",
                                "title": "Roof & facade survey photos",
                                "description": "Photos of target slopes, excluded annexes, tile close-up, and eaves ground.",
                                "parts": [
                                    {
                                        "id": _uid("slot.roof_target"),
                                        "title": "Target PV roof slope",
                                        "description": "Main roof area planned for solar modules.",
                                        "required": True,
                                        "maxAttachments": 5,
                                        "allowedAttachmentType": "Image",
                                    },
                                    {
                                        "id": _uid("slot.roof_excluded"),
                                        "title": "Excluded annex or damaged roof",
                                        "description": "Roof areas not to be covered with modules.",
                                        "required": False,
                                        "maxAttachments": 5,
                                        "allowedAttachmentType": "Image",
                                    },
                                    {
                                        "id": _uid("slot.tile_closeup"),
                                        "title": "Close-up tile profile",
                                        "description": "Close-up showing exact roof tile geometry.",
                                        "required": True,
                                        "maxAttachments": 3,
                                        "allowedAttachmentType": "Image",
                                    },
                                    {
                                        "id": _uid("slot.scaffolding_ground"),
                                        "title": "Scaffolding ground access",
                                        "description": "Ground strip along the eaves where scaffolding stands.",
                                        "required": True,
                                        "maxAttachments": 4,
                                        "allowedAttachmentType": "Image",
                                    },
                                ],
                            },
                        ],
                    },
                ],
            },
            {
                "name": "Electrical & Grid Readiness",
                "textColor": "#ffffff",
                "backgroundColor": "#5b21b6",
                "segments": [
                    {
                        "name": "Distribution Panel & Existing Generation",
                        "textColor": "#0f172a",
                        "backgroundColor": "#ede9fe",
                        "items": [
                            {
                                "id": _uid("item.panel_upgrade"),
                                "type": "Radio",
                                "title": "Does the main electrical distribution panel need upgrading?",
                                "description": "Whether the existing meter/distribution cabinet must be replaced.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.panel.yes"), "text": "Yes"},
                                    {"id": _uid("part.panel.no"), "text": "No"},
                                    {"id": _uid("part.panel.unsure"), "text": "Not sure"},
                                ],
                            },
                            {
                                "id": existing_solar_id,
                                "type": "Radio",
                                "title": "Current solar generation on site",
                                "description": "Existing rooftop PV or balcony solar unit.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": existing_solar_yes_id, "text": "Yes"},
                                    {"id": _uid("part.existing_solar.no"), "text": "No"},
                                ],
                            },
                            {
                                "id": _uid("item.existing_solar_spec"),
                                "type": "Freetext",
                                "title": "Existing solar array specification",
                                "description": "Capacity, inverter, and commissioning year if present.",
                                "required": False,
                                "rows": 2,
                                "isSingleLine": False,
                                "conditionalAction": {
                                    "action": "show",
                                    "condition": {
                                        "type": "partFilled",
                                        "filled": True,
                                        "itemId": existing_solar_id,
                                        "partId": existing_solar_yes_id,
                                    },
                                },
                            },
                            {
                                "id": _uid("item.grid_module"),
                                "type": "Radio",
                                "title": "Grid fee reduction (§ 14a EnWG)",
                                "description": "Selected § 14a EnWG tariff module.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.grid_mod.1"), "text": "Module 1 (flat rebate)"},
                                    {"id": _uid("part.grid_mod.2"), "text": "Module 2 (separate meter)"},
                                ],
                            },
                            {
                                "id": _uid("item.meter_serial"),
                                "type": "Freetext",
                                "title": "Primary electricity meter serial",
                                "description": "Meter number printed on main meter.",
                                "required": True,
                                "rows": 1,
                                "isSingleLine": True,
                            },
                            {
                                "id": _uid("item.elec_photos"),
                                "type": "Image",
                                "title": "Electrical panel photos",
                                "description": "Open distribution panel, service fuse box, and meter reading.",
                                "parts": [
                                    {
                                        "id": _uid("slot.panel_open"),
                                        "title": "Open main meter cabinet",
                                        "description": "Door open showing meters and breakers.",
                                        "required": True,
                                        "maxAttachments": 3,
                                        "allowedAttachmentType": "Image",
                                    },
                                    {
                                        "id": _uid("slot.hak"),
                                        "title": "House service fuse box (HAK)",
                                        "description": "Main service connection box and fuse rating.",
                                        "required": True,
                                        "maxAttachments": 2,
                                        "allowedAttachmentType": "Image",
                                    },
                                    {
                                        "id": _uid("slot.meter_readout"),
                                        "title": "Electricity meter 1.8.0 readout",
                                        "description": "Clear photo of serial number and 1.8.0 kWh reading.",
                                        "required": True,
                                        "maxAttachments": 2,
                                        "allowedAttachmentType": "Image",
                                    },
                                ],
                            },
                        ],
                    }
                ],
            },
            {
                "name": "Heat Pump Planning",
                "textColor": "#ffffff",
                "backgroundColor": "#0f766e",
                "segments": [
                    {
                        "name": "Thermal System & Access",
                        "textColor": "#0f172a",
                        "backgroundColor": "#ccfbf1",
                        "items": [
                            {
                                "id": _uid("item.hot_water"),
                                "type": "Checkbox",
                                "title": "Domestic hot water preparation",
                                "description": "Select all current hot water generation methods.",
                                "parts": [
                                    {
                                        "id": _uid("part.hw.cylinder"),
                                        "text": "Central hot water cylinder",
                                        "required": False,
                                    },
                                    {
                                        "id": _uid("part.hw.instant"),
                                        "text": "Electric instantaneous heater",
                                        "required": False,
                                    },
                                ],
                            },
                            {
                                "id": _uid("item.solar_thermal"),
                                "type": "Radio",
                                "title": "Existing solar thermal collectors",
                                "description": "Whether solar thermal panels are currently installed.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.st.yes"), "text": "Yes"},
                                    {"id": _uid("part.st.no"), "text": "No"},
                                ],
                            },
                            {
                                "id": _uid("item.neighbour_dist"),
                                "type": "Radio",
                                "title": "Clearance to nearest neighbour property",
                                "description": "Distance from planned outdoor heat pump to nearest neighbour.",
                                "required": True,
                                "isDropdown": False,
                                "parts": [
                                    {"id": _uid("part.nd.gt20"), "text": "Over 20 m"},
                                    {"id": _uid("part.nd.10_20"), "text": "10-20 m"},
                                    {"id": _uid("part.nd.5_10"), "text": "5-10 m"},
                                    {"id": _uid("part.nd.lt5"), "text": "Under 5 m"},
                                ],
                            },
                            {
                                "id": _uid("item.corridor"),
                                "type": "Freetext",
                                "title": "Tightest corridor and stair dimensions to utility room",
                                "description": "Minimum width and ceiling/headroom clearance along transport route.",
                                "required": True,
                                "rows": 2,
                                "isSingleLine": False,
                            },
                            {
                                "id": _uid("item.boiler_notes"),
                                "type": "Freetext",
                                "title": "Boiler room remarks",
                                "description": "Ceiling height, existing boiler age, oil tank removal, etc.",
                                "required": False,
                                "rows": 2,
                                "isSingleLine": False,
                            },
                            {
                                "id": _uid("item.hp_photos"),
                                "type": "Image",
                                "title": "Heating & outdoor unit photos",
                                "description": "Current heating room and planned outdoor unit site.",
                                "parts": [
                                    {
                                        "id": _uid("slot.boiler_room"),
                                        "title": "Existing boiler / heating room",
                                        "description": "Current boiler, hot water cylinder, and indoor unit space.",
                                        "required": True,
                                        "maxAttachments": 4,
                                        "allowedAttachmentType": "Image",
                                    },
                                    {
                                        "id": _uid("slot.outdoor_unit"),
                                        "title": "Planned outdoor heat pump position",
                                        "description": "Exterior spot showing surroundings and neighbour distance.",
                                        "required": True,
                                        "maxAttachments": 4,
                                        "allowedAttachmentType": "Image",
                                    },
                                ],
                            },
                            {
                                "id": _uid("sig.homeowner"),
                                "type": "Signature",
                                "title": "Homeowner site-visit confirmation",
                                "description": "Signed on device at visit conclusion.",
                                "required": True,
                                "locksSegment": True,
                                "signingPersonType": "Customer",
                            },
                        ],
                    }
                ],
            },
        ],
    }
