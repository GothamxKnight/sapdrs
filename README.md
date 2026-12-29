# Smart Ambulance Priority & Dynamic Routing System (SAPDRS)

An intelligent, real-time platform designed to help Emergency Medical Services (EMS) operate within the critical **"Golden Hour"**. SAPDRS computes traffic-aware optimal routes, automates nearest-unit dispatch matching, and communicates with municipal traffic signal infrastructure to trigger priority "green corridors".

---

## Core Features

* **Dynamic Two-Leg Routing Engine:** Computes and reconciles geometrically shortest paths and dynamically fastest paths across Leg 1 (dispatch → incident scene) and Leg 2 (incident scene → appropriate hospital), continuously re-evaluating every 10–15 seconds.
* **Automated Signal Pre-emption (Green Corridor):** Automatically sends authenticated pre-emption requests to municipal traffic control APIs when an ambulance is within 60–90 seconds of an intersection, releasing the override once cleared.
* **Nearest-Unit Matching:** Ranks available ambulances (ALS/BLS) by live dynamic ETA rather than straight-line distance for rapid one-tap dispatch.
* **Role-Based Interfaces:**
  * **Driver Mobile App:** Glanceable, voice-assisted turn-by-turn navigation with live signal-priority indicators and one-tap hospital routing.
  * **Dispatcher Console:** Real-time map tracking all active units, ETAs, anomaly alerts, and manual override controls.
  * **Traffic Control Admin Gateway:** Secure interface to verify, monitor, audit, or override intersection pre-emption events.

---

## System Architecture

```text
Driver App / Dispatcher Console
        │
        ▼
Core Backend Platform
 ├── Routing Engine Service ────────► Live Traffic & Mapping API
 ├── Dispatch / Matching Service
 ├── Location & Trip State Service
 ├── Notification Service ──────────► Hospital ER Alerts
 └── Audit & Logging Service
        │
        ▼
Municipal Traffic Control API Gateway (Signal Pre-emption)
```

---

## Project Structure

```text
sapdrs/
├── backend/            # Core backend services, routing engine, and API endpoints
├── .gitignore          # Ignored environment and system files
└── README.md           # Project documentation
```

---

## Setup & Installation

1. **Clone the repository**
   ```bash
   git clone https://github.com/GothamxKnight/sapdrs.git
   cd sapdrs
   ```

2. **Create and activate a virtual environment**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables**
   Create a `.env` file in the root or `backend/` directory with your required API keys (e.g., mapping/traffic provider keys, database URL, and municipal traffic gateway credentials).

---

## Running the Project

```bash
# Navigate to backend and start your server (update with your exact entry file)
cd backend
# Example for FastAPI: uvicorn main:app --reload
# Example for Flask:   python app.py
```

---

## Target Performance Benchmarks (MVP)
* **Initial Route Calculation:** `< 2 seconds`
* **Signal Pre-emption Round-Trip:** `< 2 seconds`
* **Live GPS Telemetry Updates:** `Every 2–5 seconds`
* **System Availability:** `99.9% uptime SLA`
