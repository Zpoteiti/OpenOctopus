/**
 * Zero-code desktop auto-pairing.
 *
 * When the desktop shell opens the shared web UI and the user is signed in,
 * this hook silently mints a one-time pairing code for the user's personal
 * team and hands it to the Electron main process, which pairs the device.
 *
 * Safety properties:
 * - Single-flight: React StrictMode's double effect can never mint two codes.
 * - Never auto-retries over a server identity / insecure-URL security error.
 * - Swallows all failures so login UX is never blocked.
 */

import { useEffect, useRef } from "react";

import { api as webApi } from "./api";
import {
  getDesktopApi,
  type DesktopApi,
  type DeviceServerInfoOut,
} from "./desktop";
import type { Team, User } from "./types";

export interface DesktopAutoPairDeps {
  desktopApi: DesktopApi | null;
  listTeams: () => Promise<Team[]>;
  createPairingCode: (teamId: string) => Promise<{ code: string }>;
  getToken: () => string | null;
}

export function isSecurityServerError(lastError: string | null | undefined): boolean {
  return Boolean(
    lastError &&
      (lastError.startsWith("server_identity_mismatch:") ||
        lastError.startsWith("insecure_server_url:")),
  );
}

export function shouldSkipAutoPair(info: DeviceServerInfoOut | null | undefined): boolean {
  if (!info) return true;
  if (info.status === "online" || info.status === "pairing") return true;
  if (isSecurityServerError(info.lastError)) return true;
  return false;
}

/**
 * Pure-ish helper: perform one auto-pair attempt. Returns the attempt key
 * (`user.id:serverUrl`) when an attempt was made, or null when skipped.
 */
export async function autoPairDesktopDevice(
  user: User | null,
  deps: DesktopAutoPairDeps,
  attemptedKey?: string | null,
): Promise<string | null> {
  if (!user || !deps.desktopApi?.deviceGetServerInfo || !deps.desktopApi.deviceAutoPair) {
    return null;
  }
  const info = await deps.desktopApi.deviceGetServerInfo();
  if (!info) return null;
  const key = `${user.id}:${info.serverUrl}`;
  if (attemptedKey && attemptedKey === key) return null;
  if (shouldSkipAutoPair(info)) return key;

  const teams = await deps.listTeams();
  const list = Array.isArray(teams) ? teams : [];
  const team = list.find((item) => item.is_personal) ?? list[0];
  if (!team) return key;
  const pairing = await deps.createPairingCode(team.id);
  if (!pairing?.code) return key;
  const token = deps.getToken() ?? "";
  await deps.desktopApi.deviceAutoPair({
    serverUrl: info.serverUrl,
    token,
    pairingCode: pairing.code,
    deviceName: "",
  });
  return key;
}

export function useDesktopAutoPair(user: User | null): void {
  const attemptedKeyRef = useRef<string | null>(null);
  const inFlightRef = useRef(false);
  const userId = user?.id ?? null;
  const activeUserIdRef = useRef<string | null>(userId);
  activeUserIdRef.current = userId;

  useEffect(() => {
    if (!userId) {
      attemptedKeyRef.current = null;
      return;
    }
    const desktopApi = getDesktopApi();
    if (!desktopApi?.deviceGetServerInfo || !desktopApi.deviceAutoPair) return;
    if (inFlightRef.current) return;

    inFlightRef.current = true;
    const attemptUser = user;
    void (async () => {
      try {
        const key = await autoPairDesktopDevice(
          attemptUser,
          {
            desktopApi,
            listTeams: () => webApi.listTeams(),
            createPairingCode: (teamId) => webApi.createPairingCode(teamId),
            getToken: () => {
              try {
                return localStorage.getItem("ovo-token");
              } catch {
                return null;
              }
            },
          },
          attemptedKeyRef.current,
        );
        if (key && activeUserIdRef.current === userId) {
          attemptedKeyRef.current = key;
        }
      } catch {
        // Swallow silently: auto-pairing is opportunistic, never blocking.
      } finally {
        inFlightRef.current = false;
      }
    })();
    // `user` is keyed by id so token refreshes do not re-run auto-pairing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId]);
}
