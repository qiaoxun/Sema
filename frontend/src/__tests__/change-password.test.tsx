import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { ChangePasswordPage } from '../pages/ChangePasswordPage';

const mocks = vi.hoisted(() => ({
  changePassword: vi.fn(),
  signOut: vi.fn(),
}));

vi.mock('../lib/auth', () => ({
  useAuth: () => ({
    caller: { user_id: 'alice' },
    changePassword: mocks.changePassword,
    signOut: mocks.signOut,
  }),
}));
vi.mock('../lib/i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }));

beforeEach(() => mocks.changePassword.mockResolvedValue({ user_id: 'alice' }));

it('submits current and new credentials and prevents a mismatched confirmation', async () => {
  render(<ChangePasswordPage />);
  const inputs = screen.getAllByLabelText(/changePassword\./);
  fireEvent.change(inputs[0], { target: { value: 'temporary password' } });
  fireEvent.change(inputs[1], { target: { value: 'a long new password 2026' } });
  fireEvent.change(inputs[2], { target: { value: 'a different new password 2026' } });
  fireEvent.click(screen.getByRole('button', { name: 'changePassword.submit' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('changePassword.mismatch');
  expect(mocks.changePassword).not.toHaveBeenCalled();

  fireEvent.change(inputs[2], { target: { value: 'a long new password 2026' } });
  fireEvent.click(screen.getByRole('button', { name: 'changePassword.submit' }));
  await waitFor(() => expect(mocks.changePassword).toHaveBeenCalledWith(
    'temporary password', 'a long new password 2026',
  ));
});
