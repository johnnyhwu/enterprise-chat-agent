"""Locust load test for the Enterprise Agent Platform (1,000+ concurrent users).

Usage (against running Backend BFF at http://localhost:8001):
    uv run locust -f loadtests/locustfile.py --host http://localhost:8001 \
        --headless -u 1000 -r 100 -t 2m
"""

from __future__ import annotations

import itertools
import random

from locust import HttpUser, between, task

_USER_COUNTER = itertools.count(1)

PROMPTS = [
    "What is our company travel reimbursement policy?",
    "Plot our quarterly revenue chart by region",
    "Show revenue as a table",
    "Summarise our Q4 engineering roadmap",
]


class EnterpriseAgentUser(HttpUser):
    wait_time = between(0.2, 1.0)

    def on_start(self) -> None:
        uid = next(_USER_COUNTER)
        self.user_id = f"loaduser-{uid:05d}"
        self.headers = {"Authorization": f"Bearer bearer:{self.user_id}"}
        resp = self.client.post(
            "/api/v1/sessions",
            headers=self.headers,
            json={"title": f"Load Session {self.user_id}"},
            name="/api/v1/sessions [create]",
        )
        self.session_id = resp.json()["id"] if resp.status_code == 201 else None

    @task(5)
    def send_message(self) -> None:
        if not self.session_id:
            return
        self.client.post(
            f"/api/v1/sessions/{self.session_id}/messages",
            headers=self.headers,
            json={"content": random.choice(PROMPTS)},
            name="/api/v1/sessions/:id/messages",
        )

    @task(3)
    def list_sessions_and_verify_isolation(self) -> None:
        with self.client.get(
            "/api/v1/sessions",
            headers=self.headers,
            name="/api/v1/sessions [list]",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"status {resp.status_code}")
                return
            sessions = resp.json().get("sessions", [])
            for s in sessions:
                if s.get("user_id") and s["user_id"] != self.user_id:
                    resp.failure(f"CROSS-TENANT LEAK: saw {s['user_id']} as {self.user_id}")
                    return
            resp.success()

    @task(2)
    def inspect_nodes(self) -> None:
        if not self.session_id:
            return
        self.client.get(
            f"/api/v1/sessions/{self.session_id}/nodes",
            headers=self.headers,
            name="/api/v1/sessions/:id/nodes",
        )
