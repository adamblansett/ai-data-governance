import { expect, test } from '@playwright/test';

test.describe('AI Data Governance & Cleanup Agent E2E', () => {
  test('dashboard, PII redaction/vault, dedup HITL review, and SHA-256 audit verification', async ({
    page,
  }) => {
    // 1. Dashboard loads and reports healthy mock API
    await page.goto('/');
    await expect(
      page.getByRole('heading', { name: 'AI Data Governance & Cleanup Agent' }),
    ).toBeVisible();
    await expect(page.getByText(/API Healthy \(mock\)/i)).toBeVisible();

    // 2. PII & Vault tab: scan, tokenize into encrypted vault, and audited detokenize
    await page.getByRole('button', { name: 'PII & Vault' }).click();
    await expect(
      page.getByRole('heading', { name: 'PII Detection, Masking & Encrypted Vault' }),
    ).toBeVisible();

    await page.getByRole('button', { name: 'Scan PII' }).click();
    await expect(page.getByRole('heading', { name: /Detected Entities \(\d+\)/ })).toBeVisible();
    await expect(page.getByRole('cell', { name: 'EMAIL' }).first()).toBeVisible();

    await page.locator('#pii-strategy').selectOption('tokenize');
    await page.getByRole('button', { name: 'Apply Strategy' }).click();
    await expect(page.getByText(/Vault Tokens:/)).toBeVisible();

    const tokenInput = page.locator('#detok-tokens');
    await expect(tokenInput).toHaveValue(/TOK_/);

    await page.getByRole('button', { name: 'Detokenize' }).click();
    await expect(page.getByText(/"resolved"/)).toBeVisible();

    // Also test non-reversible redaction strategy
    await page.locator('#pii-strategy').selectOption('redact');
    await page.getByRole('button', { name: 'Apply Strategy' }).click();
    await expect(page.getByText(/\[REDACTED_EMAIL\]/)).toBeVisible();

    // 3. Duplicate Merge tab: analyze sample duplicates and queue HITL merge proposal
    await page.getByRole('button', { name: 'Duplicate Merge' }).click();
    await expect(
      page.getByRole('heading', { name: 'Fuzzy Entity Resolution & Survivorship Merging' }),
    ).toBeVisible();

    await page.getByRole('button', { name: 'Analyze Duplicates' }).click();
    const proposeButton = page.getByRole('button', { name: 'Propose Merge (HITL)' }).first();
    await expect(proposeButton).toBeVisible();
    await proposeButton.click();

    await expect(page.getByText(/Queued merge proposal for/i)).toBeVisible();

    // 4. Approvals & Audit tab: approve + apply HITL proposal, then verify SHA-256 hash chain
    await page.getByRole('button', { name: /Approvals & Audit/ }).click();
    await expect(
      page.getByRole('heading', { name: 'Human-in-the-Loop Approval Queue' }),
    ).toBeVisible();

    const approveButton = page.getByRole('button', { name: 'Approve' }).first();
    await expect(approveButton).toBeVisible();
    await approveButton.click();

    const applyButton = page.getByRole('button', { name: 'Apply Change' }).first();
    await expect(applyButton).toBeVisible();
    await applyButton.click();

    await expect(page.getByText('applied', { exact: true }).first()).toBeVisible();

    // Verify immutable SHA-256 hash chain
    await page.getByRole('button', { name: 'Verify Hash Chain' }).click();
    await expect(page.getByText(/Hash chain verified across \d+ event\(s\)/)).toBeVisible();
    await expect(page.getByRole('cell', { name: 'proposal.applied' }).first()).toBeVisible();
  });
});
