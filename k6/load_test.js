/**
 * k6 load test
 *
 * All virtual users share one demo token and one source IP, so the per-user and per-IP
 * limits apply to the whole test. Most requests are therefore answered with 429; the
 * test reports allowed (200) and rate-limited (429) requests and their latencies separately.
 *
 *   k6 run k6/load_test.js
 *   k6 run -e BASE_URL=http://localhost:8000 k6/load_test.js
 */

import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';

const errorRate = new Rate('errors');
const latency = new Trend('latency_ms', true);
const limited = new Rate('rate_limited');            // share of requests answered with 429
const allowedLatency = new Trend('allowed_latency_ms', true);  // latency of 200 responses only
const rejectedLatency = new Trend('rejected_latency_ms', true); // latency of 429 responses only
const allowedCount = new Counter('allowed_requests');
const limitedCount = new Counter('limited_requests');

export const options = {
  stages: [
    { duration: '10s', target: 10 },
    { duration: '20s', target: 30 },
    { duration: '15s', target: 50 },
    { duration: '10s', target: 0 },
  ],
  thresholds: {
    http_req_duration: ['p(95)<300'],
    errors: ['rate<0.15'],
  },
};

function login() {
  const res = http.post(`${BASE_URL}/auth/token`, JSON.stringify({
    username: 'demo',
    password: 'demopass',
  }), { headers: { 'Content-Type': 'application/json' } });
  if (res.status === 200) return res.json('access_token');
  return null;
}

export function setup() {
  return { token: login() };
}

export default function (data) {
  const token = data.token;
  const headers = token
    ? { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }
    : { 'Content-Type': 'application/json' };

  // Mix of endpoints
  const endpoints = [
    { method: 'GET', url: `${BASE_URL}/api/public` },
    { method: 'GET', url: `${BASE_URL}/api/protected`, headers },
    { method: 'GET', url: `${BASE_URL}/proxy/upstream/get`, headers },
  ];

  const ep = endpoints[Math.floor(Math.random() * endpoints.length)];
  const res = http.request(ep.method, ep.url, null, {
    headers: ep.headers || {},
  });

  const ok = check(res, {
    'status 200 or 429': (r) => r.status === 200 || r.status === 429,
  });
  errorRate.add(!ok);
  latency.add(res.timings.duration);
  limited.add(res.status === 429);
  if (res.status === 200) {
    allowedCount.add(1);
    allowedLatency.add(res.timings.duration);
  } else if (res.status === 429) {
    limitedCount.add(1);
    rejectedLatency.add(res.timings.duration);
  }
  sleep(0.05 + Math.random() * 0.1);
}
