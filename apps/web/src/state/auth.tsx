/** Auth state: bearer token + current user (token persisted for reloads). */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import { api, setAccessToken, setUnauthorizedHandler } from "../lib/api";
import type { User } from "../lib/types";

const TOKEN_KEY = "ovo-token";

interface AuthContextValue {
  user: User | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<User>;
  register: (email: string, password: string, displayName: string) => Promise<User>;
  logout: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState<boolean>(Boolean(localStorage.getItem(TOKEN_KEY)));

  const applyToken = useCallback((token: string) => {
    localStorage.setItem(TOKEN_KEY, token);
    setAccessToken(token);
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      localStorage.removeItem(TOKEN_KEY);
      setAccessToken(null);
      setUser(null);
    });
    const token = localStorage.getItem(TOKEN_KEY);
    if (!token) {
      setAccessToken(null);
      setLoading(false);
      return;
    }
    setAccessToken(token);
    api
      .me()
      .then((me) => setUser(me))
      .catch(() => {
        localStorage.removeItem(TOKEN_KEY);
        setAccessToken(null);
        setUser(null);
      })
      .finally(() => setLoading(false));
  }, []);

  const login = useCallback(
    async (email: string, password: string): Promise<User> => {
      const response = await api.login(email, password);
      applyToken(response.access_token);
      setUser(response.user);
      return response.user;
    },
    [applyToken],
  );

  const register = useCallback(
    async (email: string, password: string, displayName: string): Promise<User> => {
      const response = await api.register(email, password, displayName);
      applyToken(response.access_token);
      setUser(response.user);
      return response.user;
    },
    [applyToken],
  );

  const logout = useCallback(() => {
    localStorage.removeItem(TOKEN_KEY);
    setAccessToken(null);
    setUser(null);
  }, []);

  const value = useMemo(
    () => ({ user, loading, login, register, logout }),
    [user, loading, login, register, logout],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext);
  if (!context) throw new Error("useAuth must be used inside <AuthProvider>");
  return context;
}