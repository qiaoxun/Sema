import { useState, type FormEvent } from 'react';
import { LogOut, KeyRound } from 'lucide-react';
import { ApiError } from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n } from '../lib/i18n';

export function ChangePasswordPage() {
  const { changePassword, signOut, caller } = useAuth();
  const { t } = useI18n();
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError('');
    if (next !== confirm) {
      setError(t('changePassword.mismatch'));
      return;
    }
    setBusy(true);
    try {
      await changePassword(current, next);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : t('changePassword.failed'));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="min-h-screen sl-blueprint-grid flex items-center justify-center p-5">
      <section className="sl-card w-full max-w-md rounded-xl p-6 sm:p-8 space-y-5">
        <div className="flex items-center gap-3">
          <span className="w-10 h-10 rounded-lg bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] grid place-items-center">
            <KeyRound className="w-5 h-5" />
          </span>
          <div>
            <h1 className="text-xl font-bold">{t('changePassword.title')}</h1>
            <p className="text-xs text-[var(--sl-ink-muted)]">{caller?.user_id}</p>
          </div>
        </div>
        <p className="text-sm text-[var(--sl-ink-muted)]">{t('changePassword.description')}</p>
        <form className="space-y-4" onSubmit={(event) => void submit(event)}>
          <label className="block text-xs font-medium space-y-1.5">
            <span>{t('changePassword.current')}</span>
            <input required type="password" autoComplete="current-password" value={current}
              onChange={(event) => setCurrent(event.target.value)}
              className="w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-2 text-sm" />
          </label>
          <label className="block text-xs font-medium space-y-1.5">
            <span>{t('changePassword.next')}</span>
            <input required minLength={12} maxLength={256} type="password" autoComplete="new-password" value={next}
              onChange={(event) => setNext(event.target.value)}
              className="w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-2 text-sm" />
          </label>
          <label className="block text-xs font-medium space-y-1.5">
            <span>{t('changePassword.confirm')}</span>
            <input required minLength={12} maxLength={256} type="password" autoComplete="new-password" value={confirm}
              onChange={(event) => setConfirm(event.target.value)}
              className="w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-2 text-sm" />
          </label>
          {error && <p role="alert" className="text-sm text-[var(--sl-crimson)]">{error}</p>}
          <div className="flex items-center gap-2">
            <button disabled={busy} type="submit" className="flex-1 rounded-md bg-[var(--sl-accent)] px-3 py-2 text-sm font-semibold text-white disabled:opacity-60">
              {busy ? t('changePassword.saving') : t('changePassword.submit')}
            </button>
            <button type="button" onClick={signOut} className="inline-flex items-center gap-1.5 rounded-md border border-[var(--sl-border-strong)] px-3 py-2 text-sm">
              <LogOut className="w-4 h-4" />{t('common.signOut')}
            </button>
          </div>
        </form>
      </section>
    </main>
  );
}
