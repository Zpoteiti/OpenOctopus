/** Sensitive-page detection heuristics: CAPTCHA / 2FA / payment / login. */

import { describe, expect, it } from "vitest";

import { detectSensitivePage } from "../src/main/cobrowser/heuristics";

describe("detectSensitivePage", () => {
  it("detects CAPTCHA challenges from URL, text, and Chinese copy", () => {
    expect(detectSensitivePage({ url: "https://example.com/recaptcha/v2" }).kind).toBe("captcha");
    expect(detectSensitivePage({ url: "https://challenges.cloudflare.com/turnstile" }).kind).toBe(
      "captcha",
    );
    expect(
      detectSensitivePage({ url: "https://example.com", textSnippet: "Verify you are human" }).kind,
    ).toBe("captcha");
    expect(
      detectSensitivePage({ url: "https://example.com", textSnippet: "请完成人机验证" }).kind,
    ).toBe("captcha");
    expect(
      detectSensitivePage({ url: "https://example.com", title: "安全验证" }).kind,
    ).toBe("captcha");
  });

  it("detects 2FA/OTP pages with auth route or input cues", () => {
    expect(
      detectSensitivePage({
        url: "https://example.com/login",
        title: "Two-factor authentication",
        textSnippet: "Enter the 6-digit code from your authenticator app",
      }).kind,
    ).toBe("2fa");
    expect(
      detectSensitivePage({
        url: "https://example.com/account/verify",
        textSnippet: "请输入验证码",
      }).kind,
    ).toBe("2fa");
    expect(
      detectSensitivePage({
        url: "https://bank.example.com/",
        textSnippet: "请输入动态口令",
      }).kind,
    ).toBe("2fa");
    expect(detectSensitivePage({ url: "https://example.com/2fa" }).kind).toBe("2fa");
  });

  it("does not false-trigger on blog articles mentioning 2FA or 验证码", () => {
    expect(
      detectSensitivePage({
        url: "https://example.com/blog/how-to-enable-2fa",
        title: "How to enable 2FA on GitHub",
        textSnippet:
          "In this guide we walk through the settings menu and explain what two-factor authentication means.",
        hasPasswordField: false,
      }).triggered,
    ).toBe(false);
    expect(
      detectSensitivePage({
        url: "https://example.com/blog/verification-codes-explained",
        title: "验证码是如何工作的",
        textSnippet: "本文介绍验证码的历史与原理。",
      }).triggered,
    ).toBe(false);
  });

  it("detects payment/checkout pages only on payment hosts/paths or strong phrases", () => {
    expect(detectSensitivePage({ url: "https://checkout.stripe.com/c/pay" }).kind).toBe("payment");
    expect(detectSensitivePage({ url: "https://shop.example.com/checkout" }).kind).toBe("payment");
    expect(detectSensitivePage({ url: "https://bank.example.com/3d-secure" }).kind).toBe("payment");
    expect(
      detectSensitivePage({ url: "https://shop.example.com/pay", textSnippet: "Enter card number and CVV" }).kind,
    ).toBe("payment");
    expect(
      detectSensitivePage({ url: "https://shop.example.com/pay", textSnippet: "确认支付" }).kind,
    ).toBe("payment");
    expect(
      detectSensitivePage({ url: "https://example.com/", textSnippet: "收银台" }).kind,
    ).toBe("payment");

    // Normal docs that merely mention "payment" do not trigger.
    expect(
      detectSensitivePage({
        url: "https://docs.example.com/guides/payment-integration",
        title: "Payment integration guide",
        textSnippet: "This guide explains payment webhooks and settlement timelines.",
      }).triggered,
    ).toBe(false);
  });

  it("detects login only with a password field on an auth-like route", () => {
    expect(
      detectSensitivePage({
        url: "https://example.com/login",
        hasPasswordField: true,
      }).kind,
    ).toBe("login");
    expect(
      detectSensitivePage({
        url: "https://accounts.google.com/signin/v2/identifier",
        hasPasswordField: true,
      }).kind,
    ).toBe("login");
    expect(
      detectSensitivePage({
        url: "https://example.com/auth/sso",
        hasPasswordField: true,
      }).kind,
    ).toBe("login");

    // Password-like field on a non-auth page is not a login route trigger.
    expect(
      detectSensitivePage({
        url: "https://docs.example.com/article",
        hasPasswordField: true,
      }).triggered,
    ).toBe(false);
    // Login route without a password field (e.g. navbar link) does not trigger.
    expect(
      detectSensitivePage({
        url: "https://example.com/login",
        hasPasswordField: false,
      }).triggered,
    ).toBe(false);
  });

  it("returns not triggered for normal pages", () => {
    expect(
      detectSensitivePage({
        url: "https://example.com/articles/hello",
        title: "Hello World",
        textSnippet: "A regular article about octopuses.",
        hasPasswordField: false,
      }),
    ).toEqual({ triggered: false });
  });
});
