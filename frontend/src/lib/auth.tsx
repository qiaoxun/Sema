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
} from './api';

interface AuthContextValue {
  caller: CallerIdentity | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  signInWithToken: (token: string) => Promise<CallerIdentity>;
  probeGateway: () => Promise<CallerIdentity>;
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

  const signInWithToken = useCallback(
    async (rawToken: string): Promise<CallerIdentity> => {
      const trimmed = rawToken.trim();
      const identity = await apiFetch<CallerIdentity>('/api/v1/auth/me', {
        token: trimmed,
        skipUnauthorizedEvent: true,
      });
      setStoredToken(trimmed);
      if (!getLastTraceId() && identity.trace_id) {
        setLastTraceId(identity.trace_id);
      }
      queryClient.clear();
      setCaller(identity);
      return identity;
    },
    [queryClient],
  );

  const probeGateway = useCallback(async (): Promise<CallerIdentity> => {
    const identity = await apiFetch<CallerIdentity>('/api/v1/auth/me', {
      skipAuth: true,
      skipUnauthorizedEvent: true,
    });
    setStoredToken(null);
    if (!getLastTraceId() && identity.trace_id) {
      setLastTraceId(identity.trace_id);
    }
    queryClient.clear();
    setCaller(identity);
    return identity;
  }, [queryClient]);

  const signOut = useCallback(() => {
    resetSession();
    setLastTraceId(null);
  }, [resetSession]);

  const value = useMemo<AuthContextValue>(
    () => ({
      caller,
      isLoading,
      isAuthenticated: caller !== null,
      signInWithToken,
      probeGateway,
      signOut,
    }),
    [caller, isLoading, signInWithToken, probeGateway, signOut],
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
