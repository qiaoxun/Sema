import {
  Activity,
  Bot,
  ChevronLeft,
  ChevronRight,
  Compass,
  Database,
  FileCode2,
  Globe,
  KeyRound,
  LogOut,
  Moon,
  ScrollText,
  Shield,
  SlidersHorizontal,
  Sun,
  Terminal,
  Users,
} from 'lucide-react';
import { useEffect, useState, type ComponentType, type ReactNode } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import { getLastTraceId, subscribeLastTraceId } from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n, type TranslationKey } from '../lib/i18n';
import { useTheme } from '../lib/theme';

interface NavItem {
  to: string;
  labelKey: TranslationKey;
  icon: ComponentType<{ className?: string }>;
  adminOnly: boolean;
  platformAdminOnly?: boolean;
  code: string;
}

const NAV_ITEMS: NavItem[] = [
  { to: '/', labelKey: 'nav.overview', icon: Activity, adminOnly: false, code: '00' },
  { to: '/datasources', labelKey: 'nav.datasources', icon: Database, adminOnly: true, code: '01' },
  { to: '/models', labelKey: 'nav.models', icon: FileCode2, adminOnly: true, code: '02' },
  { to: '/playground', labelKey: 'nav.playground', icon: Terminal, adminOnly: false, code: '03' },
  { to: '/agent', labelKey: 'nav.askAgent', icon: Bot, adminOnly: false, code: '04' },
  { to: '/audit', labelKey: 'nav.audit', icon: ScrollText, adminOnly: true, code: '05' },
  { to: '/users', labelKey: 'nav.users', icon: Users, adminOnly: true, code: '06' },
  { to: '/tokens', labelKey: 'nav.tokens', icon: KeyRound, adminOnly: true, code: '07' },
  {
    to: '/settings',
    labelKey: 'nav.settings',
    icon: SlidersHorizontal,
    adminOnly: true,
    platformAdminOnly: true,
    code: '08',
  },
];

export function AppShell({ children }: { children: ReactNode }) {
  const { caller, signOut } = useAuth();
  const { locale, toggleLocale, t } = useI18n();
  const { theme, toggleTheme } = useTheme();
  const location = useLocation();
  const [collapsed, setCollapsed] = useState(false);
  const [traceId, setTraceId] = useState<string | null>(
    () => getLastTraceId() ?? caller?.trace_id ?? null,
  );

  useEffect(() => {
    setTraceId(getLastTraceId() ?? caller?.trace_id ?? null);
    return subscribeLastTraceId((next) => {
      setTraceId(next ?? caller?.trace_id ?? null);
    });
  }, [caller?.trace_id]);

  if (!caller) {
    return null;
  }

  const visibleNavItems = NAV_ITEMS.filter(
    (item) =>
      (!item.adminOnly || caller.is_admin) &&
      (!item.platformAdminOnly || caller.is_platform_admin),
  );

  const activeItem =
    visibleNavItems.find((item) =>
      item.to === '/'
        ? location.pathname === '/'
        : location.pathname.startsWith(item.to),
    ) ?? visibleNavItems[0];

  return (
    <div className="min-h-screen flex bg-[var(--sl-bg)] text-[var(--sl-ink)]">
      {/* Precision Industrial Sidebar */}
      <aside
        className={`shrink-0 border-r border-[var(--sl-border)] bg-[var(--sl-surface)] flex flex-col transition-[width] duration-200 ${
          collapsed ? 'w-[68px]' : 'w-[248px]'
        }`}
      >
        <div className="h-14 px-3.5 border-b border-[var(--sl-border)] flex items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-8 h-8 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] flex items-center justify-center shrink-0">
              <Compass className="w-4 h-4" />
            </div>
            {!collapsed && (
              <div className="min-w-0">
                <div className="text-sm font-bold tracking-tight truncate">
                  {t('brand.title')}
                </div>
                <div className="text-[10px] font-mono uppercase tracking-widest text-[var(--sl-ink-subtle)] truncate">
                  {t('brand.subtitle')}
                </div>
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={() => setCollapsed((prev) => !prev)}
            aria-label={collapsed ? t('nav.expandSidebar') : t('nav.collapseSidebar')}
            className="p-1.5 rounded border border-transparent hover:border-[var(--sl-border)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] transition-colors"
          >
            {collapsed ? (
              <ChevronRight className="w-4 h-4" />
            ) : (
              <ChevronLeft className="w-4 h-4" />
            )}
          </button>
        </div>

        <nav aria-label={t('nav.primaryLabel')} className="flex-1 p-2.5 space-y-1">
          {visibleNavItems.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === '/'}
                className={({ isActive }) =>
                  `group flex items-center gap-2.5 px-2.5 py-2 rounded-md text-sm font-medium border transition-colors ${
                    isActive
                      ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] border-[var(--sl-accent)]/30'
                      : 'border-transparent text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] hover:bg-[var(--sl-bg)]'
                  }`
                }
              >
                <Icon className="w-4 h-4 shrink-0" />
                {!collapsed && (
                  <>
                    <span className="flex-1 truncate">{t(item.labelKey)}</span>
                    <span className="font-mono text-[10px] text-[var(--sl-ink-subtle)]">
                      {item.code}
                    </span>
                  </>
                )}
              </NavLink>
            );
          })}
        </nav>

        <div className="p-3 border-t border-[var(--sl-border)]">
          {!collapsed ? (
            <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5 space-y-1.5">
              <div className="flex items-center justify-between text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                <span>{t('brand.gridLabel')}</span>
                {caller.is_platform_admin ? (
                  <span className="px-1.5 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold">
                    {t('common.platformBadge')}
                  </span>
                ) : caller.is_admin ? (
                  <span className="px-1.5 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold">
                    {t('common.adminBadge')}
                  </span>
                ) : null}
              </div>
              <div className="text-xs font-mono truncate text-[var(--sl-ink)]">
                {caller.tenant_id} / {caller.user_id}
              </div>
              <div className="text-[11px] font-mono text-[var(--sl-ink-muted)] truncate">
                [{caller.roles.join(', ')}]
              </div>
            </div>
          ) : (
            <div className="flex justify-center" title={`${caller.tenant_id}/${caller.user_id}`}>
              <Shield className="w-4 h-4 text-[var(--sl-accent)]" />
            </div>
          )}
        </div>
      </aside>

      {/* Main Workspace */}
      <div className="flex-1 min-w-0 flex flex-col">
        {/* Top Telemetry Bar */}
        <header className="h-14 border-b border-[var(--sl-border)] bg-[var(--sl-surface)] px-4 sm:px-6 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <span className="font-mono text-xs px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-subtle)]">
              {activeItem.code}
            </span>
            <h1 className="text-sm font-semibold tracking-tight truncate">
              {t(activeItem.labelKey)}
            </h1>
          </div>

          <div className="flex items-center gap-2 flex-wrap justify-end">
            {/* X-Trace-Id Telemetry Pill */}
            <div
              data-testid="trace-id-pill"
              className="hidden md:flex items-center gap-1.5 px-2.5 py-1 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] font-mono text-[11px] text-[var(--sl-ink-muted)]"
              title="X-Trace-Id"
            >
              <span className="text-[var(--sl-ink-subtle)]">{t('common.trace')}:</span>
              <span className="text-[var(--sl-ink)] max-w-[160px] truncate">
                {traceId ?? t('common.none')}
              </span>
            </div>

            {/* Caller Identity & SQL Visibility Pill */}
            <div className="hidden lg:flex items-center gap-2 px-2.5 py-1 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs">
              <span className="font-mono text-[var(--sl-ink-muted)]">
                {caller.tenant_id}
              </span>
              <span className="text-[var(--sl-border-strong)]">/</span>
              <span className="font-semibold text-[var(--sl-ink)]">
                {caller.user_id}
              </span>
              <span
                className={`font-mono text-[10px] px-1.5 py-0.5 rounded font-semibold ${
                  caller.can_view_compiled_sql
                    ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                    : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
                }`}
              >
                {caller.can_view_compiled_sql
                  ? t('common.sqlVisible')
                  : t('common.sqlMasked')}
              </span>
            </div>

            {/* Locale Toggle */}
            <button
              type="button"
              onClick={toggleLocale}
              aria-label={t('common.switchLanguage')}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-xs font-mono font-medium text-[var(--sl-ink)] transition-colors"
            >
              <Globe className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
              <span>{locale === 'zh-CN' ? '中文 / EN' : 'EN / 中文'}</span>
            </button>

            {/* Theme Toggle */}
            <button
              type="button"
              onClick={toggleTheme}
              aria-label={t('common.toggleTheme')}
              className="inline-flex items-center justify-center p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-[var(--sl-ink)] transition-colors"
            >
              {theme === 'dark' ? (
                <Sun className="w-4 h-4 text-[var(--sl-amber)]" />
              ) : (
                <Moon className="w-4 h-4 text-[var(--sl-ink-muted)]" />
              )}
            </button>

            {/* Sign Out */}
            <button
              type="button"
              onClick={signOut}
              aria-label={t('common.signOut')}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-surface)] hover:border-[var(--sl-crimson)]/50 hover:text-[var(--sl-crimson)] text-xs font-medium text-[var(--sl-ink-muted)] transition-colors"
            >
              <LogOut className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">{t('common.signOut')}</span>
            </button>
          </div>
        </header>

        {/* Page Content */}
        <main className="flex-1 sl-blueprint-grid p-4 sm:p-6 overflow-y-auto">
          <div className="max-w-7xl mx-auto">{children}</div>
        </main>
      </div>
    </div>
  );
}
