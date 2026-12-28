from locust import HttpUser, between, task


class LedgerHealthUser(HttpUser):
    # Wait between 100ms and 300ms between requests per simulated user.
    wait_time = between(0.1, 0.3)

    @task
    def check_health(self):
        # Poll the database readiness probe to measure response latency under load.
        self.client.get("/health")
