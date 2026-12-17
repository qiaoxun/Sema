import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';

export type Locale = 'zh-CN' | 'en-US';

const LOCALE_STORAGE_KEY = 'sl_locale';

const zhCN = {
  'brand.title': 'SemanticLayer',
  'brand.subtitle': '语义层控制台',
  'brand.gridLabel': 'CONTROL PLANE // v1',

  'common.loading': '正在初始化工作区…',
  'common.signOut': '退出登录',
  'common.switchLanguage': '切换语言',
  'common.toggleTheme': '切换主题',
  'common.light': '浅色',
  'common.dark': '深色',
  'common.copy': '复制',
  'common.copied': '已复制',
  'common.refresh': '刷新',
  'common.comingSoon': '下一阶段交付',
  'common.adminRequired': '需要管理员权限',
  'common.adminRequiredDesc': '当前账号不具备管理权限，仅可访问概览与 Agent 查询沙盒。',
  'common.backToOverview': '返回概览',
  'common.statusOk': '正常',
  'common.statusReady': '就绪',
  'common.statusDegraded': '降级 / 未就绪',
  'common.statusUnavailable': '不可达',
  'common.sqlVisible': 'SQL: VISIBLE',
  'common.sqlMasked': 'SQL: MASKED',
  'common.adminBadge': 'ADMIN',
  'common.platformBadge': 'PLATFORM',
  'common.tenant': '租户',
  'common.user': '用户',
  'common.roles': '角色',
  'common.trace': 'TRACE',
  'common.none': '—',

  'nav.overview': '概览',
  'nav.datasources': '数据源',
  'nav.models': '语义建模',
  'nav.playground': '查询沙盒',
  'nav.audit': '查询审计',
  'nav.collapseSidebar': '折叠侧栏',
  'nav.expandSidebar': '展开侧栏',

  'login.title': '语义层控制台登录',
  'login.subtitle': '输入零信任 Bearer JWT 令牌，或探测上游 API 网关注入的认证会话。',
  'login.tokenLabel': 'Bearer JWT Token（访问令牌）',
  'login.tokenPlaceholder': 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...',
  'login.showToken': '显示令牌',
  'login.hideToken': '隐藏令牌',
  'login.signIn': '登录控制台',
  'login.signingIn': '正在验证身份…',
  'login.probeGateway': '探测网关认证会话',
  'login.probingGateway': '正在探测网关…',
  'login.gatewayHint': '若控制台部署在认证网关后方，可直接点击探测 /api/v1/auth/me。',
  'login.cliTitle': '本地开发快速签发令牌',
  'login.cliDesc': '使用后端 CLI 工具生成带租户与角色声明的 HS256 JWT：',
  'login.emptyTokenError': '请先输入有效的 Bearer JWT 令牌。',
  'login.authFailed': '认证失败，请检查令牌签名、过期时间或网关配置。',
  'login.gatewayNotAuthenticated': '未检测到上游网关认证头（返回 401）。请粘贴 Bearer Token 登录。',

  'overview.title': '系统总览与控制平面',
  'overview.subtitle': '实时监控后端探针、元数据资产规模，并按 Flow A 链路推进建模与查询验证。',
  'overview.healthTitle': '运行健康探针',
  'overview.liveness': '存活探针 (/healthz)',
  'overview.readiness': '就绪探针 (/readyz)',
  'overview.metaDb': 'MetadataDB',
  'overview.irCache': 'DomainIR Cache',
  'overview.assetsTitle': '租户资产与审计概览',
  'overview.datasourcesCount': '已接入数据源',
  'overview.domainsCount': '语义域总数',
  'overview.publishedDomains': '已发布',
  'overview.auditCount': '累计审计查询',
  'overview.recentAudits': '最近审计摘要',
  'overview.noAudits': '暂无查询审计记录。',
  'overview.nonAdminNoticeTitle': '分析师只读视图',
  'overview.nonAdminNoticeDesc': '当前会话为非管理员身份，管理端统计接口已按零信任边界隐藏。请使用右侧或下方入口进入查询沙盒。',
  'overview.flowTitle': 'Flow A 核心工作流',
  'overview.flowSubtitle': '从物理数仓接驳到语义发布、Agent 沙盒验证与执行审计的标准路径',
  'overview.step1Title': '01 · 接入与元数据采集',
  'overview.step1Desc': '注册只读数仓连接、测试权限边界并抓取表结构快照。',
  'overview.step2Title': '02 · YAML 语义建模',
  'overview.step2Desc': '基于快照生成实体/指标/关系 YAML，执行静态校验与发布。',
  'overview.step3Title': '03 · Agent 查询沙盒',
  'overview.step3Desc': '四步渐进式调用检索、模型详情、枚举消歧与 DSL 编译执行。',
  'overview.step4Title': '04 · 执行审计与血缘',
  'overview.step4Desc': '按租户与状态检索历史查询 DSL、耗时指标与权限脱敏 SQL。',
  'overview.enterStep': '进入模块',
  'overview.restrictedStep': '仅限管理员',

  'placeholder.datasourcesTitle': '数据源与表结构浏览器',
  'placeholder.datasourcesDesc': 'Phase 2 将在此提供数据源加密 CRUD、只读连通性检测及 schema_snapshots 抽屉浏览。',
  'placeholder.modelsTitle': 'YAML 语义建模工作室',
  'placeholder.modelsDesc': 'Phase 3 将在此提供多文件 YAML 编辑器、行级校验诊断与 React Flow 关系图谱。',
  'placeholder.playgroundTitle': 'Agent 工具链与 DSL 查询沙盒',
  'placeholder.playgroundDesc': 'Phase 4 将在此提供 4 步渐进式语义检索、维度消歧与 DSL 编译执行调试器。',
  'placeholder.auditTitle': '查询审计控制台',
  'placeholder.auditDesc': 'Phase 4 将在此提供分页审计日志筛选、耗时分布及 SQL 脱敏详情抽屉。',
} as const;

export type TranslationKey = keyof typeof zhCN;

const enUS: Record<TranslationKey, string> = {
  'brand.title': 'SemanticLayer',
  'brand.subtitle': 'Control Plane',
  'brand.gridLabel': 'CONTROL PLANE // v1',

  'common.loading': 'Initializing workspace…',
  'common.signOut': 'Sign Out',
  'common.switchLanguage': 'Switch language',
  'common.toggleTheme': 'Toggle theme',
  'common.light': 'Light',
  'common.dark': 'Dark',
  'common.copy': 'Copy',
  'common.copied': 'Copied',
  'common.refresh': 'Refresh',
  'common.comingSoon': 'Coming in next phase',
  'common.adminRequired': 'Administrator Access Required',
  'common.adminRequiredDesc': 'Your caller identity does not have admin privileges. Overview and Agent Sandbox remain accessible.',
  'common.backToOverview': 'Back to Overview',
  'common.statusOk': 'OK',
  'common.statusReady': 'Ready',
  'common.statusDegraded': 'Degraded / Not Ready',
  'common.statusUnavailable': 'Unreachable',
  'common.sqlVisible': 'SQL: VISIBLE',
  'common.sqlMasked': 'SQL: MASKED',
  'common.adminBadge': 'ADMIN',
  'common.platformBadge': 'PLATFORM',
  'common.tenant': 'Tenant',
  'common.user': 'User',
  'common.roles': 'Roles',
  'common.trace': 'TRACE',
  'common.none': '—',

  'nav.overview': 'Overview',
  'nav.datasources': 'DataSources',
  'nav.models': 'Modeling Studio',
  'nav.playground': 'Agent Sandbox',
  'nav.audit': 'Query Audit',
  'nav.collapseSidebar': 'Collapse sidebar',
  'nav.expandSidebar': 'Expand sidebar',

  'login.title': 'SemanticLayer Console Sign In',
  'login.subtitle': 'Authenticate with a zero-trust Bearer JWT token or probe an upstream gateway session.',
  'login.tokenLabel': 'Bearer JWT Token',
  'login.tokenPlaceholder': 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...',
  'login.showToken': 'Show token',
  'login.hideToken': 'Hide token',
  'login.signIn': 'Sign In',
  'login.signingIn': 'Verifying identity…',
  'login.probeGateway': 'Probe Gateway Session',
  'login.probingGateway': 'Probing gateway…',
  'login.gatewayHint': 'If deployed behind an authenticating reverse proxy, probe /api/v1/auth/me directly.',
  'login.cliTitle': 'Local Development Token Quick-Start',
  'login.cliDesc': 'Mint a signed HS256 JWT with tenant & role claims using the backend CLI:',
  'login.emptyTokenError': 'Please enter a valid Bearer JWT token.',
  'login.authFailed': 'Authentication failed. Check token signature, expiration, or gateway headers.',
  'login.gatewayNotAuthenticated': 'No upstream gateway authentication detected (401). Sign in with a Bearer token.',

  'overview.title': 'Overview & Telemetry',
  'overview.subtitle': 'Live backend probes, tenant asset inventory, and Flow A operational workflow.',
  'overview.healthTitle': 'Runtime Health Probes',
  'overview.liveness': 'Liveness (/healthz)',
  'overview.readiness': 'Readiness (/readyz)',
  'overview.metaDb': 'MetadataDB',
  'overview.irCache': 'DomainIR Cache',
  'overview.assetsTitle': 'Tenant Inventory & Audit Summary',
  'overview.datasourcesCount': 'Datasources',
  'overview.domainsCount': 'Semantic Domains',
  'overview.publishedDomains': 'Published',
  'overview.auditCount': 'Audited Queries',
  'overview.recentAudits': 'Recent Audit Summary',
  'overview.noAudits': 'No query audit entries recorded yet.',
  'overview.nonAdminNoticeTitle': 'Analyst Scoped Session',
  'overview.nonAdminNoticeDesc': 'Admin inventory endpoints are hidden under zero-trust RBAC. Use the Agent Sandbox to search models and run DSL queries.',
  'overview.flowTitle': 'Flow A Operational Workflow',
  'overview.flowSubtitle': 'End-to-end path from physical warehouse ingestion to governed semantic execution',
  'overview.step1Title': '01 · Connect & Crawl',
  'overview.step1Desc': 'Register read-only warehouse datasources, verify grants, and snapshot physical schemas.',
  'overview.step2Title': '02 · Model & Publish',
  'overview.step2Desc': 'Author YAML entities, dimensions, and metrics with static validation and atomic publish.',
  'overview.step3Title': '03 · Query & Verify',
  'overview.step3Desc': 'Exercise the 4-step agent tool chain: search, model details, enum lookup, and DSL run.',
  'overview.step4Title': '04 · Audit & Lineage',
  'overview.step4Desc': 'Inspect paginated query audit records, execution latency, and role-masked compiled SQL.',
  'overview.enterStep': 'Open',
  'overview.restrictedStep': 'Admin Only',

  'placeholder.datasourcesTitle': 'DataSources & Schema Explorer',
  'placeholder.datasourcesDesc': 'Phase 2 will deliver encrypted datasource CRUD, read-only probes, and schema_snapshots inspection.',
  'placeholder.modelsTitle': 'YAML Semantic Modeling Studio',
  'placeholder.modelsDesc': 'Phase 3 will deliver multi-file YAML editing, line-level diagnostics, and React Flow ER graphs.',
  'placeholder.playgroundTitle': 'Agent Tool & DSL Sandbox',
  'placeholder.playgroundDesc': 'Phase 4 will deliver the 4-step progressive retrieval, enum lookup, and DSL execution workbench.',
  'placeholder.auditTitle': 'Query Audit Console',
  'placeholder.auditDesc': 'Phase 4 will deliver filtered audit pagination, latency telemetry, and role-masked SQL drawers.',
};

const dictionaries: Record<Locale, Record<TranslationKey, string>> = {
  'zh-CN': zhCN,
  'en-US': enUS,
};

interface I18nContextValue {
  locale: Locale;
  setLocale: (next: Locale) => void;
  toggleLocale: () => void;
  t: (key: TranslationKey) => string;
}

const I18nContext = createContext<I18nContextValue | null>(null);

function readInitialLocale(): Locale {
  try {
    return localStorage.getItem(LOCALE_STORAGE_KEY) === 'en-US' ? 'en-US' : 'zh-CN';
  } catch {
    return 'zh-CN';
  }
}

export function I18nProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(readInitialLocale);

  useEffect(() => {
    document.documentElement.lang = locale;
  }, [locale]);

  const setLocale = useCallback((next: Locale) => {
    setLocaleState(next);
    try {
      localStorage.setItem(LOCALE_STORAGE_KEY, next);
    } catch {
      // ignore storage errors in restricted contexts
    }
  }, []);

  const toggleLocale = useCallback(() => {
    setLocale(locale === 'zh-CN' ? 'en-US' : 'zh-CN');
  }, [locale, setLocale]);

  const t = useCallback(
    (key: TranslationKey) => dictionaries[locale][key],
    [locale],
  );

  const value = useMemo<I18nContextValue>(
    () => ({ locale, setLocale, toggleLocale, t }),
    [locale, setLocale, toggleLocale, t],
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nContextValue {
  const ctx = useContext(I18nContext);
  if (!ctx) {
    throw new Error('useI18n must be used within an I18nProvider');
  }
  return ctx;
}
