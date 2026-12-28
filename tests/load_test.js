import http from 'k6/http';
import { check } from 'k6';

// Simulate 20 concurrent users for 10 seconds and fail if p95 latency exceeds 200ms.
export const options = {
  vus: 20,
  duration: '10s',
  thresholds: {
    http_req_duration: ['p(95)<200'],
    http_req_failed: ['rate<0.01'],
  },
};

export default function () {
  // Send a GET request to the health check endpoint and verify HTTP 200.
  const res = http.get('http://localhost:8000/health');
  check(res, { 'status is 200': (r) => r.status === 200 });
}
