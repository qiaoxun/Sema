import { useQueryClient } from '@tanstack/react-query';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import {
  ApiError,
  apiFetch,
  getLastTraceId,
  getStoredToken,
  setLastTraceId,
  setStoredToken,
  subscribeUnauthorized,
  type CallerIdentity,
  type LoginResponse,
} from './api';

interface AuthContextValue {
  caller: CallerIdentity | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  signInWithPassword: (username: string, password: string) => Promise<CallerIdentity>;
  signInWithToken: (token: string) => Promise<CallerIdentity>;
  probeGateway: () => Promise<CallerIdentity>;
  changePassword: (currentPassword: string, newPassword: string) => Promise<CallerIdentity>;
  signOut: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [caller, setCaller] = useState<CallerIdentity | null>(null);
  const [isLoading, setIsLoading] = useState<boolean>(true);

  const resetSession = useCallback(() => {
    setStoredToken(null);
    setCaller(null);
    queryClient.clear();
  }, [queryClient]);

  const applyAuthenticatedSession = useCallback(
    (identity: CallerIdentity, token: string | null): CallerIdentity => {
      setStoredToken(token);
      if (!getLastTraceId() && identity.trace_id) {
        setLastTraceId(identity.trace_id);
      }
      queryClient.clear();
      setCaller(identity);
      return identity;
    },
    [queryClient],
  );

  useEffect(() => {
    return subscribeUnauthorized(() => {
      resetSession();
    });
  }, [resetSession]);

  useEffect(() => {
    let active = true;

    async function bootstrap() {
      try {
        const identity = await apiFetch<CallerIdentity>('/api/v1/auth/me', {
          skipUnauthorizedEvent: true,
        });
        if (!active) return;
        if (!getLastTraceId() && identity.trace_id) {
          setLastTraceId(identity.trace_id);
        }
        setCaller(identity);
      } catch (err) {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) {
          if (getStoredToken()) {
            setStoredToken(null);
          }
        }
        setCaller(null);
      } finally {
        if (active) {
          setIsLoading(false);
        }
      }
    }

    void bootstrap();
    return () => {
      active = false;
    };
  }, []);

  const signInWithPassword = useCallback(
    async (username: string, password: string): Promise<CallerIdentity> => {
      const response = await apiFetch<LoginResponse>('/api/v1/auth/login', {
        method: 'POST',
        skipAuth: true,
        skipUnauthorizedEvent: true,
        body: JSON.stringify({
          username: username.trim(),
          password,
        }),
      });
      return applyAuthenticatedSession(response.caller, response.access_token);
    },
    [applyAuthenticatedSession],
  );

  const signInWithToken = useCallback(
    async (rawToken: string): Promise<CallerIdentity> => {
      const trimmed = rawToken.trim();
      const identity = await apiFetch<CallerIdentity>('/api/v1/auth/me', {
        token: trimmed,
        skipUnauthorizedEvent: true,
      });
      return applyAuthenticatedSession(identity, trimmed);
    },
    [applyAuthenticatedSession],
  );

  const probeGateway = useCallback(async (): Promise<CallerIdentity> => {
    const identity = await apiFetch<CallerIdentity>('/api/v1/auth/me', {
      skipAuth: true,
      skipUnauthorizedEvent: true,
    });
    return applyAuthenticatedSession(identity, null);
  }, [applyAuthenticatedSession]);

  const changePassword = useCallback(
    async (currentPassword: string, newPassword: string): Promise<CallerIdentity> => {
      const response = await apiFetch<LoginResponse>('/api/v1/auth/change-password', {
        method: 'POST',
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
        }),
      });
      return applyAuthenticatedSession(response.caller, response.access_token);
    },
    [applyAuthenticatedSession],
  );

  const signOut = useCallback(() => {
    resetSession();
    setLastTraceId(null);
  }, [resetSession]);

  const value = useMemo<AuthContextValue>(
    () => ({
      caller,
      isLoading,
      isAuthenticated: caller !== null,
      signInWithPassword,
      signInWithToken,
      probeGateway,
      changePassword,
      signOut,
    }),
    [caller, isLoading, signInWithPassword, signInWithToken, probeGateway, changePassword, signOut],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return ctx;
}
