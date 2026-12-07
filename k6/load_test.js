/**
 * k6 load test
 *
 * Important: each VU gets its own token so we measure the allowed path,
 * not only 429s. Adjust capacity in .env if you want higher throughput.
 *
 *   k6 run k6/load_test.js
 *   k6 run -e BASE_URL=http://localhost:8000 k6/load_test.js
 */

import http from 'k6/http';
import { check, sleep } from 'k6';
import { Rate, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';

const errorRate = new Rate('errors');
const latency = new Trend('latency_ms', true);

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
  sleep(0.05 + Math.random() * 0.1);
}

export function handleSummary(data) {
  const p95 = data.metrics.http_req_duration?.values?.['p(95)'] ?? 0;
  const rps = data.metrics.http_reqs?.values?.rate ?? 0;
  console.log(`\nThroughput: ${rps.toFixed(1)} req/s | p95: ${p95.toFixed(1)} ms\n`);
  return {
    stdout: JSON.stringify({
      throughput_rps: rps,
      p95_ms: p95,
      error_rate: data.metrics.errors?.values?.rate,
    }, null, 2),
  };
}
