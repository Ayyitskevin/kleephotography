import base from './playwright.config.mjs';

// Same browser, viewports and rules as the journeys, against the seeded demo studio.
const baseURL = 'http://127.0.0.1:8411';

export default {
  ...base,
  testMatch: 'demo-sweep.mjs',
  // Every page is only read, so the tests can share the server.
  fullyParallel: true,
  workers: 2,
  timeout: 240_000,
  outputDir: 'test-results/demo',
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/demo' }]],
  use: { ...base.use, baseURL, reducedMotion: 'reduce' },
  webServer: {
    ...base.webServer,
    command: '../../.venv/bin/python ../../scripts/demo.py --port 8411 --photos 6',
    url: `${baseURL}/healthz`,
  },
};
