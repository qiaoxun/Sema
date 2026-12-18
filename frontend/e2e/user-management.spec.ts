import { expect, test } from '@playwright/test';

const baseCaller = {
  tenant_id: 'default', user_id: 'admin', roles: ['admin', 'platform_admin'],
  org_scopes: [], allow_unbounded_partition_scan: false, can_view_compiled_sql: true,
  trace_id: 'tr-e2e', is_admin: true, is_platform_admin: true,
};

test('bootstrap user must change password before entering the console', async ({ page }) => {
  let changed = false;
  let loginBody: Record<string, string> | null = null;
  let changeBody: Record<string, string> | null = null;

  await page.route('**/healthz', (route) => route.fulfill({ json: { status: 'ok' } }));
  await page.route('**/readyz', (route) => route.fulfill({ json: { status: 'ready' } }));
  await page.route('**/api/v1/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === '/api/v1/auth/me') {
      if (changed) {
        return route.fulfill({ json: { ...baseCaller, must_change_password: false } });
      }
      return route.fulfill({
        status: 401,
        json: { detail: { error_code: 'INVALID_SESSION', message: 'Sign in' } },
      });
    }
    if (url.pathname === '/api/v1/auth/login' && request.method() === 'POST') {
      loginBody = request.postDataJSON() as Record<string, string>;
      return route.fulfill({ json: {
        access_token: 'temporary-token', token_type: 'bearer', expires_in: 600,
        caller: { ...baseCaller, must_change_password: true },
      } });
    }
    if (url.pathname === '/api/v1/auth/change-password' && request.method() === 'POST') {
      changeBody = request.postDataJSON() as Record<string, string>;
      changed = true;
      return route.fulfill({ json: {
        access_token: 'normal-token', token_type: 'bearer', expires_in: 28800,
        caller: { ...baseCaller, must_change_password: false },
      } });
    }
    return route.fulfill({ json: {} });
  });

  await page.goto('/');
  await page.locator('#username-input').fill('admin');
  await page.locator('#password-input').fill('local-console-change-2026');
  await page.locator('button[type="submit"]').click();

  await expect(page).toHaveURL(/\/change-password$/);
  await expect(page.getByRole('heading', { name: '请更改临时密码' })).toBeVisible();
  await page.locator('input[autocomplete="current-password"]').fill('local-console-change-2026');
  await page.locator('input[autocomplete="new-password"]').nth(0).fill('a strong personal phrase 2026');
  await page.locator('input[autocomplete="new-password"]').nth(1).fill('a strong personal phrase 2026');
  await page.getByRole('button', { name: '更改密码并继续' }).click();

  await expect.poll(() => changeBody).toEqual({
    current_password: 'local-console-change-2026',
    new_password: 'a strong personal phrase 2026',
  });
  expect(loginBody).toEqual({ username: 'admin', password: 'local-console-change-2026' });
});

test('platform admin creates a tenant user with editable role and scope tags', async ({ page }) => {
  let createBody: Record<string, unknown> | null = null;
  await page.route('**/healthz', (route) => route.fulfill({ json: { status: 'ok' } }));
  await page.route('**/readyz', (route) => route.fulfill({ json: { status: 'ready' } }));
  await page.route('**/api/v1/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === '/api/v1/auth/me') {
      return route.fulfill({ json: { ...baseCaller, must_change_password: false } });
    }
    if (url.pathname === '/api/v1/admin/users/tenants') {
      return route.fulfill({ json: { items: ['tenant-a'] } });
    }
    if (url.pathname === '/api/v1/admin/users' && request.method() === 'GET') {
      return route.fulfill({ json: { items: [], total: 0, limit: 25, offset: 0 } });
    }
    if (url.pathname === '/api/v1/admin/users' && request.method() === 'POST') {
      createBody = request.postDataJSON() as Record<string, unknown>;
      return route.fulfill({ status: 201, json: {
        id: '00000000-0000-0000-0000-000000000001',
        username: 'analyst-one', tenant_id: 'tenant-a', roles: ['analyst', 'auditor'],
        org_scopes: ['finance/east'], is_active: true, must_change_password: true,
        version: 1, last_login_at: null,
        created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
      } });
    }
    return route.fulfill({ json: {} });
  });

  await page.goto('/users');
  await expect(page.getByTestId('users-page')).toBeVisible();
  await page.getByRole('button', { name: '创建用户' }).click();
  await page.locator('input[name="username"]').fill('analyst-one');
  await page.locator('input[name="password"]').fill('a strong initial password');
  await page.locator('input[name="tenant_id"]').fill('tenant-a');
  const roles = page.getByLabel('角色（逗号分隔）');
  await roles.fill('auditor');
  await roles.press('Enter');
  const scopes = page.getByLabel('组织范围（逗号分隔）');
  await scopes.fill('finance/east');
  await scopes.press('Enter');
  await page.getByRole('button', { name: '保存' }).click();

  await expect.poll(() => createBody).toMatchObject({
    username: 'analyst-one', tenant_id: 'tenant-a',
    roles: ['analyst', 'auditor'], org_scopes: ['finance/east'],
    password: 'a strong initial password', confirm_new_tenant: false,
  });
});
