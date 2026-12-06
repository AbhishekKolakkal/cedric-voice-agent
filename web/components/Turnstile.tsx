"use client";
// Cloudflare Turnstile widget (explicit rendering, no extra package).
// onToken gets the token when the check passes and null when it expires or fails.
import { forwardRef, useEffect, useImperativeHandle, useRef } from "react";

type TurnstileApi = {
  render(el: HTMLElement, opts: Record<string, unknown>): string;
  reset(id?: string): void;
  remove(id?: string): void;
};
declare global {
  interface Window { turnstile?: TurnstileApi }
}

const SCRIPT = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
let loading: Promise<void> | null = null;

function loadScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve();
  loading ??= new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = SCRIPT;
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => { loading = null; reject(new Error("could not load the bot check")); };
    document.head.appendChild(s);
  });
  return loading;
}

export type TurnstileHandle = { reset(): void };

const Turnstile = forwardRef<TurnstileHandle, { siteKey: string; onToken: (t: string | null) => void }>(
  function Turnstile({ siteKey, onToken }, ref) {
    const box = useRef<HTMLDivElement>(null);
    const widget = useRef<string | null>(null);
    const cb = useRef(onToken);
    cb.current = onToken;

    useImperativeHandle(ref, () => ({
      reset() {
        if (widget.current && window.turnstile) window.turnstile.reset(widget.current);
      },
    }), []);

    useEffect(() => {
      let gone = false;
      loadScript().then(() => {
        if (gone || !box.current || !window.turnstile) return;
        widget.current = window.turnstile.render(box.current, {
          sitekey: siteKey,
          action: "start-demo",
          callback: (t: string) => cb.current(t),
          "expired-callback": () => cb.current(null),
          "error-callback": () => cb.current(null),
        });
      }).catch(() => cb.current(null));
      return () => {
        gone = true;
        if (widget.current && window.turnstile) window.turnstile.remove(widget.current);
        widget.current = null;
      };
    }, [siteKey]);

    return <div ref={box} className="turnstile" />;
  },
);

export default Turnstile;
