import {
  AlertCircle,
  Check,
  Compass,
  Copy,
  Eye,
  EyeOff,
  Globe,
  KeyRound,
  Lock,
  Moon,
  Radio,
  Sun,
  Terminal,
  UserRound,
} from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { ApiError } from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n } from '../lib/i18n';
import { useTheme } from '../lib/theme';

const DEV_TOKEN_CMD =
  'semanticctl dev-token --tenant-id default --user-id dev-admin --roles admin';

type LoginMode = 'password' | 'token';

export function LoginPage() {
  const { signInWithPassword, signInWithToken, probeGateway } = useAuth();
  const { locale, toggleLocale, t } = useI18n();
  const { theme, toggleTheme } = useTheme();

  const [mode, setMode] = useState<LoginMode>('password');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);

  const [token, setToken] = useState('');
  const [showToken, setShowToken] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [probing, setProbing] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  function switchMode(nextMode: LoginMode) {
    if (nextMode === mode) return;
    setMode(nextMode);
    setErrorMsg(null);
  }

  async function handlePasswordSubmit(e: FormEvent) {
    e.preventDefault();
    const cleanUsername = username.trim();
    if (!cleanUsername || !password) {
      setErrorMsg(t('login.emptyCredentialsError'));
      return;
    }

    setErrorMsg(null);
    setSubmitting(true);
    try {
      await signInWithPassword(cleanUsername, password);
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(`${err.errorCode}: ${err.message}`);
      } else {
        setErrorMsg(t('login.authFailed'));
      }
    } finally {
      setSubmitting(false);
    }
  }

  async function handleTokenSubmit(e: FormEvent) {
    e.preventDefault();
    const trimmed = token.trim();
    if (!trimmed) {
      setErrorMsg(t('login.emptyTokenError'));
      return;
    }

    setErrorMsg(null);
    setSubmitting(true);
    try {
      await signInWithToken(trimmed);
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(`${err.errorCode}: ${err.message}`);
      } else {
        setErrorMsg(t('login.authFailed'));
      }
    } finally {
      setSubmitting(false);
    }
  }

  async function handleProbeGateway() {
    setErrorMsg(null);
    setProbing(true);
    try {
      await probeGateway();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setErrorMsg(t('login.gatewayNotAuthenticated'));
      } else if (err instanceof ApiError) {
        setErrorMsg(`${err.errorCode}: ${err.message}`);
      } else {
        setErrorMsg(t('login.authFailed'));
      }
    } finally {
      setProbing(false);
    }
  }

  async function handleCopyCommand() {
    try {
      await navigator.clipboard?.writeText(DEV_TOKEN_CMD);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // ignore clipboard errors in non-HTTPS contexts
    }
  }

  return (
    <div className="min-h-screen sl-blueprint-grid text-[var(--sl-ink)] flex flex-col">
      {/* Top Bar */}
      <header className="h-14 px-6 border-b border-[var(--sl-border)] bg-[var(--sl-surface)]/90 backdrop-blur-sm flex items-center justify-between">
        <div className="flex items-center gap-2.5">
          <div className="w-7 h-7 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] flex items-center justify-center">
            <Compass className="w-4 h-4" />
          </div>
          <span className="font-bold text-sm tracking-tight">{t('brand.title')}</span>
          <span className="hidden sm:inline font-mono text-[10px] uppercase tracking-widest px-1.5 py-0.5 rounded border border-[var(--sl-border)] text-[var(--sl-ink-subtle)]">
            {t('brand.gridLabel')}
          </span>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={toggleLocale}
            aria-label={t('common.switchLanguage')}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-xs font-mono font-medium transition-colors"
          >
            <Globe className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>{locale === 'zh-CN' ? '中文 / EN' : 'EN / 中文'}</span>
          </button>

          <button
            type="button"
            onClick={toggleTheme}
            aria-label={t('common.toggleTheme')}
            className="inline-flex items-center justify-center p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] transition-colors"
          >
            {theme === 'dark' ? (
              <Sun className="w-4 h-4 text-[var(--sl-amber)]" />
            ) : (
              <Moon className="w-4 h-4 text-[var(--sl-ink-muted)]" />
            )}
          </button>
        </div>
      </header>

      {/* Main Centered Auth Card */}
      <main className="flex-1 flex items-center justify-center p-4 sm:p-8">
        <div className="w-full max-w-lg space-y-4">
          <section className="sl-card rounded-lg shadow-sm overflow-hidden">
            <div className="px-6 py-5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)]">
              <div className="flex items-center gap-2 font-mono text-[11px] uppercase tracking-widest text-[var(--sl-accent)] mb-1.5">
                <KeyRound className="w-3.5 h-3.5" />
                <span>ZERO-TRUST AUTHENTICATION</span>
              </div>
              <h1 className="text-xl font-bold tracking-tight">{t('login.title')}</h1>
              <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">
                {t('login.subtitle')}
              </p>

              {/* Mode Switcher */}
              <div
                role="tablist"
                aria-label={t('login.title')}
                className="mt-4 grid grid-cols-2 gap-1 p-1 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)]"
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={mode === 'password'}
                  data-testid="login-tab-password"
                  onClick={() => switchMode('password')}
                  className={`inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded text-xs font-semibold transition-colors ${
                    mode === 'password'
                      ? 'bg-[var(--sl-accent)] text-white dark:text-[#0C1014] shadow-xs'
                      : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
                  }`}
                >
                  <UserRound className="w-3.5 h-3.5" />
                  <span>{t('login.modePassword')}</span>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={mode === 'token'}
                  data-testid="login-tab-token"
                  onClick={() => switchMode('token')}
                  className={`inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded text-xs font-semibold transition-colors ${
                    mode === 'token'
                      ? 'bg-[var(--sl-accent)] text-white dark:text-[#0C1014] shadow-xs'
                      : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
                  }`}
                >
                  <KeyRound className="w-3.5 h-3.5" />
                  <span>{t('login.modeToken')}</span>
                </button>
              </div>
            </div>

            <div className="p-6 space-y-5">
              {errorMsg && (
                <div
                  role="alert"
                  className="flex items-start gap-2.5 p-3 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs"
                >
                  <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                  <span className="font-mono break-all">{errorMsg}</span>
                </div>
              )}

              {mode === 'password' ? (
                <form onSubmit={handlePasswordSubmit} className="space-y-4">
                  <div>
                    <label
                      htmlFor="username-input"
                      className="block text-xs font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1.5"
                    >
                      {t('login.usernameLabel')}
                    </label>
                    <div className="relative">
                      <UserRound className="w-4 h-4 text-[var(--sl-ink-subtle)] absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                      <input
                        id="username-input"
                        type="text"
                        value={username}
                        onChange={(e) => setUsername(e.target.value)}
                        placeholder={t('login.usernamePlaceholder')}
                        autoComplete="username"
                        spellCheck={false}
                        className="w-full pl-9 pr-3 py-2.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm text-[var(--sl-ink)] placeholder:text-[var(--sl-ink-subtle)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                      />
                    </div>
                  </div>

                  <div>
                    <label
                      htmlFor="password-input"
                      className="block text-xs font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1.5"
                    >
                      {t('login.passwordLabel')}
                    </label>
                    <div className="relative">
                      <Lock className="w-4 h-4 text-[var(--sl-ink-subtle)] absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                      <input
                        id="password-input"
                        type={showPassword ? 'text' : 'password'}
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                        placeholder={t('login.passwordPlaceholder')}
                        autoComplete="current-password"
                        className="w-full pl-9 pr-10 py-2.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm text-[var(--sl-ink)] placeholder:text-[var(--sl-ink-subtle)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                      />
                      <button
                        type="button"
                        onClick={() => setShowPassword((prev) => !prev)}
                        aria-label={showPassword ? t('login.hidePassword') : t('login.showPassword')}
                        className="absolute right-2.5 top-1/2 -translate-y-1/2 p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]"
                      >
                        {showPassword ? (
                          <EyeOff className="w-4 h-4" />
                        ) : (
                          <Eye className="w-4 h-4" />
                        )}
                      </button>
                    </div>
                  </div>

                  <button
                    type="submit"
                    disabled={submitting}
                    className="w-full inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-sm font-semibold transition-colors disabled:opacity-60"
                  >
                    <KeyRound className="w-4 h-4" />
                    <span>{submitting ? t('login.signingIn') : t('login.signIn')}</span>
                  </button>
                </form>
              ) : (
                <form onSubmit={handleTokenSubmit} className="space-y-4">
                  <div>
                    <label
                      htmlFor="bearer-token-input"
                      className="block text-xs font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1.5"
                    >
                      {t('login.tokenLabel')}
                    </label>
                    <div className="relative">
                      <input
                        id="bearer-token-input"
                        type={showToken ? 'text' : 'password'}
                        value={token}
                        onChange={(e) => setToken(e.target.value)}
                        placeholder={t('login.tokenPlaceholder')}
                        autoComplete="off"
                        spellCheck={false}
                        className="w-full pl-3 pr-10 py-2.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] placeholder:text-[var(--sl-ink-subtle)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                      />
                      <button
                        type="button"
                        onClick={() => setShowToken((prev) => !prev)}
                        aria-label={showToken ? t('login.hideToken') : t('login.showToken')}
                        className="absolute right-2.5 top-1/2 -translate-y-1/2 p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]"
                      >
                        {showToken ? (
                          <EyeOff className="w-4 h-4" />
                        ) : (
                          <Eye className="w-4 h-4" />
                        )}
                      </button>
                    </div>
                  </div>

                  <div className="flex flex-col sm:flex-row gap-2.5">
                    <button
                      type="submit"
                      disabled={submitting || probing}
                      className="flex-1 inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-sm font-semibold transition-colors disabled:opacity-60"
                    >
                      <KeyRound className="w-4 h-4" />
                      <span>{submitting ? t('login.signingIn') : t('login.signIn')}</span>
                    </button>

                    <button
                      type="button"
                      onClick={handleProbeGateway}
                      disabled={submitting || probing}
                      className="inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-sm font-medium text-[var(--sl-ink)] transition-colors disabled:opacity-60"
                    >
                      <Radio className="w-4 h-4 text-[var(--sl-accent)]" />
                      <span>{probing ? t('login.probingGateway') : t('login.probeGateway')}</span>
                    </button>
                  </div>

                  <p className="text-xs text-[var(--sl-ink-subtle)]">
                    {t('login.gatewayHint')}
                  </p>
                </form>
              )}
            </div>
          </section>

          {/* CLI Quick-Start Card (Token Mode) */}
          {mode === 'token' && (
            <section className="sl-card rounded-lg p-5 space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-semibold text-[var(--sl-ink)]">
                  <Terminal className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                  <span>{t('login.cliTitle')}</span>
                </div>
                <button
                  type="button"
                  onClick={handleCopyCommand}
                  className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-[11px] font-mono text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] transition-colors"
                >
                  {copied ? (
                    <>
                      <Check className="w-3 h-3 text-[var(--sl-emerald)]" />
                      <span className="text-[var(--sl-emerald)]">{t('common.copied')}</span>
                    </>
                  ) : (
                    <>
                      <Copy className="w-3 h-3" />
                      <span>{t('common.copy')}</span>
                    </>
                  )}
                </button>
              </div>
              <p className="text-xs text-[var(--sl-ink-muted)]">{t('login.cliDesc')}</p>
              <pre className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] overflow-x-auto">
                <code>{DEV_TOKEN_CMD}</code>
              </pre>
            </section>
          )}
        </div>
      </main>
    </div>
  );
}
