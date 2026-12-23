/**
 * Auth state: bearer token + current user (token persisted for reloads).
 *
 * Step 7 addition: `setSessionToken(token, user?)` signs the user in
 * seamlessly (no full reload) — used by the OAuth completion page — and
 * `refreshMe()` re-fetches the authoritative profile.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { api, setAccessToken, setUnauthorizedHandler } from "../lib/api";
import { PENDING_BIND_TOKEN_KEY, POST_SIGNUP_SETUP_KEY } from "../lib/sessionKeys";
import type { User } from "../lib/types";

const TOKEN_KEY = "ovo-token";

interface AuthContextValue {
  user: User | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<User>;
  register: (
    email: string,
    password: string,
    displayName: string,
    verificationCode?: string,
    inviteCode?: string,
    turnstileToken?: string,
  ) => Promise<User>;
  logout: () => void;
  /** Adopt a fresh session token (OAuth flows); refreshes the profile when
   *  no user object is supplied. Never reloads the page. */
  setSessionToken: (token: string, user?: User | null) => Promise<void>;
  refreshMe: () => Promise<User | null>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState<boolean>(Boolean(localStorage.getItem(TOKEN_KEY)));
  const autoTimezoneSynced = useRef<Set<string>>(new Set());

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

  // PR #152: first-time silent browser timezone detection. Runs at most once
  // per user id and never surfaces errors (unmocked endpoints / restricted
  // environments must not break auth).
  useEffect(() => {
    if (!user || user.timezone) return;
    if (autoTimezoneSynced.current.has(user.id)) return;
    autoTimezoneSynced.current.add(user.id);
    let detected = "";
    try {
      detected = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
    } catch {
      return;
    }
    if (!detected) return;
    api
      .updateMe({ timezone: detected })
      .then((updated) => {
        if (updated && updated.id === user.id) {
          setUser((prev) => (prev && prev.id === user.id ? updated : prev));
        }
      })
      .catch(() => undefined);
  }, [user]);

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
    async (
      email: string,
      password: string,
      displayName: string,
      verificationCode?: string,
      inviteCode?: string,
      turnstileToken?: string,
    ): Promise<User> => {
      const response = await api.register(
        email,
        password,
        displayName,
        verificationCode,
        inviteCode,
        turnstileToken,
      );
      // Set the post-signup setup marker synchronously BEFORE `setUser` so
      // `LoginGate`'s very first render already sees it (never hijack /channels/bind).
      try {
        if (!sessionStorage.getItem(PENDING_BIND_TOKEN_KEY)) {
          sessionStorage.setItem(POST_SIGNUP_SETUP_KEY, "1");
        }
      } catch {
        // Ignore storage failures.
      }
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

  const setSessionToken = useCallback(
    async (token: string, knownUser?: User | null): Promise<void> => {
      applyToken(token);
      if (knownUser) {
        setUser(knownUser);
        return;
      }
      try {
        const me = await api.me();
        setUser(me);
      } catch {
        // The token is installed; the profile sync can retry on the next call.
        setUser(null);
      }
    },
    [applyToken],
  );

  const refreshMe = useCallback(async (): Promise<User | null> => {
    const me = await api.me();
    setUser(me);
    return me;
  }, []);

  const value = useMemo(
    () => ({ user, loading, login, register, logout, setSessionToken, refreshMe }),
    [user, loading, login, register, logout, setSessionToken, refreshMe],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext);
  if (!context) throw new Error("useAuth must be used inside <AuthProvider>");
  return context;
}