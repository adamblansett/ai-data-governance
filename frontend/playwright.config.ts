import { defineConfig, devices } from '@playwright/test';

const backendPort = Number(process.env.E2E_BACKEND_PORT || 8010);
const frontendPort = Number(process.env.E2E_FRONTEND_PORT || 4173);
const backendUrl = `http://127.0.0.1:${backendPort}`;
const frontendUrl = `http://127.0.0.1:${frontendPort}`;
const pythonBin = process.env.E2E_PYTHON_BIN || 'python3';

export default defineConfig({
  testDir: './e2e',
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: 1,
  timeout: 30_000,
  reporter: process.env.CI ? [['github'], ['list']] : 'list',
  use: {
    baseURL: frontendUrl,
    trace: 'on-first-retry',
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
  webServer: [
    {
      command:
        `DATABASE_URL=sqlite+aiosqlite:///:memory: ` +
        `LLM_DEFAULT_PROVIDER=mock ` +
        `RATE_LIMIT_ENABLED=false ` +
        `CELERY_TASK_ALWAYS_EAGER=true ` +
        `${pythonBin} -m uvicorn app.main:app --host 127.0.0.1 --port ${backendPort}`,
      cwd: '../backend',
      url: `${backendUrl}/api/v1/health/ready`,
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      command: `VITE_API_TARGET=${backendUrl} npm run dev -- --host 127.0.0.1 --port ${frontendPort} --strictPort`,
      url: frontendUrl,
      reuseExistingServer: false,
      timeout: 60_000,
    },
  ],
});
