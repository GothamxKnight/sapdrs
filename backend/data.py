"""Static seed data for the SAPDRS Greater Noida prototype.

All coordinates are approximate. Signals and ambulance start positions are
snapped to the nearest drivable road via OSRM at server start-up, so small
inaccuracies are corrected automatically. Edit freely.
"""

CITY_CENTER = {"lat": 28.4730, "lng": 77.5040, "zoom": 13}

# Multiplier applied to travel time when the "traffic jam" toggle is ON.
# Routes crossing the JAM_ZONES below are penalised more heavily.
JAM_MULTIPLIER = 2.2

# Simulated dwell times (in simulated seconds).
SCENE_HOLD_S = 60.0
HOSPITAL_HOLD_S = 45.0

HOSPITALS = [
    {"id": "H1", "name": "Yatharth Super Speciality Hospital", "short": "Yatharth", "lat": 28.4792, "lng": 77.5196},
    {"id": "H2", "name": "Sharda Hospital", "short": "Sharda", "lat": 28.4726, "lng": 77.4864},
    {"id": "H3", "name": "Kailash Hospital", "short": "Kailash", "lat": 28.4547, "lng": 77.5012},
    {"id": "H4", "name": "Fortis Hospital", "short": "Fortis", "lat": 28.4875, "lng": 77.5060},
]

_RAW_SIGNALS = [
    ("S01", "Pari Chowk", 28.4655, 77.5112),
    ("S02", "Alpha Commercial Belt", 28.4768, 77.5145),
    ("S03", "Beta-1 Chowk", 28.4745, 77.5033),
    ("S04", "Gamma-1 Crossing", 28.4690, 77.5075),
    ("S05", "Delta-1 Crossing", 28.4812, 77.5178),
    ("S06", "Knowledge Park II", 28.4670, 77.4935),
    ("S07", "Knowledge Park III (Sharda Univ.)", 28.4731, 77.4905),
    ("S08", "Jagat Farm", 28.4585, 77.5045),
    ("S09", "Omega-1 Chowk", 28.4600, 77.5200),
    ("S10", "Surajpur Chowk", 28.4890, 77.5020),
    ("S11", "Mahamaya Flyover Junction", 28.4860, 77.5160),
    ("S12", "Ecotech-3 Crossing", 28.4540, 77.4930),
    ("S13", "Chi Chowk", 28.4650, 77.5000),
]

# Each signal runs a fixed-time cycle: green -> yellow -> red.
SIGNALS = [
    {
        "id": sid,
        "name": name,
        "lat": lat,
        "lng": lng,
        "green_s": 30,
        "yellow_s": 4,
        "red_s": 36,
        "offset_s": (idx * 23) % 70,
        "snapped": False,
    }
    for idx, (sid, name, lat, lng) in enumerate(_RAW_SIGNALS)
]

AMBULANCES = [
    {"id": "AMB-01", "name": "ALS-01 · Yatharth Base", "lat": 28.4780, "lng": 77.5180},
    {"id": "AMB-02", "name": "ALS-02 · Sharda Base", "lat": 28.4715, "lng": 77.4880},
    {"id": "AMB-03", "name": "BLS-03 · Kailash Base", "lat": 28.4560, "lng": 77.5000},
    {"id": "AMB-04", "name": "ALS-04 · Fortis Base", "lat": 28.4865, "lng": 77.5050},
    {"id": "AMB-05", "name": "BLS-05 · Pari Chowk Post", "lat": 28.4660, "lng": 77.5100},
]

# Congestion hot-spots used when the traffic-jam toggle is ON.
JAM_ZONES = [
    {"name": "Pari Chowk", "lat": 28.4655, "lng": 77.5112, "radius_m": 700},
    {"name": "Alpha Commercial Belt", "lat": 28.4768, "lng": 77.5145, "radius_m": 600},
    {"name": "Knowledge Park III", "lat": 28.4731, "lng": 77.4905, "radius_m": 600},
]