/**
 * Why the microphone refuses to start, and which address does work (ADR-0026).
 *
 * The rule is a browser rule, not a Bayaan one: `navigator.mediaDevices` is only
 * exposed in a **secure context** — an `https://` page, or `http://localhost`.
 * A mosque PC opened from a phone at `http://192.168.1.17:8000` is therefore
 * never offered a microphone at all, and the browser says so in its own words
 * ("site is not secure"), which reads like a Bayaan bug to the operator.
 *
 * Keeping the decision in a pure function here means the cockpit can explain it
 * *before* a button is pressed, and the explanation can be tested without a
 * browser.
 */

export interface MicrophoneGuidance {
  /** Machine-readable cause, for tests and for future telemetry. */
  reason: "insecure-http" | "untrusted-certificate";
  /** One sentence, plain language, safe to render as-is. */
  message: string;
  /**
   * The address the operator should open instead, or null when there is none
   * (e.g. a page already on https that the browser still distrusts).
   */
  secureUrl: string | null;
}

const LOCAL_HOSTNAMES = new Set([
  "localhost",
  "127.0.0.1",
  "::1",
  "[::1]",
  "0.0.0.0",
]);

export function isLocalHostname(hostname: string): boolean {
  return LOCAL_HOSTNAMES.has(hostname.trim().toLowerCase());
}

export interface OriginFacts {
  hostname: string;
  /** `location.protocol`, e.g. "http:" or "https:". */
  protocol: string;
  /** `window.isSecureContext`. */
  secureContext: boolean;
  /** The HTTPS port the server reports (ADR-0026); 8443 when unknown. */
  httpsPort?: number | null;
}

export const DEFAULT_HTTPS_PORT = 8443;

/**
 * Return null when a microphone can be requested, or the reason it cannot.
 */
export function microphoneGuidance(facts: OriginFacts): MicrophoneGuidance | null {
  if (facts.secureContext || isLocalHostname(facts.hostname)) {
    return null;
  }
  const port = facts.httpsPort && facts.httpsPort > 0 ? facts.httpsPort : DEFAULT_HTTPS_PORT;
  if (facts.protocol === "https:") {
    // Already https yet not a secure context: the browser has rejected the
    // certificate, so repeating the URL would not help - the trust step would.
    return {
      reason: "untrusted-certificate",
      message:
        "The browser did not accept this server's HTTPS certificate, so it " +
        "blocks microphone access. Accept the certificate warning for this " +
        "address once, then reload the page.",
      secureUrl: null,
    };
  }
  const secureUrl = `https://${facts.hostname}:${port}`;
  return {
    reason: "insecure-http",
    message:
      `The microphone is blocked because this page was opened over http://` +
      `${facts.hostname}. Browsers only allow microphone capture on HTTPS ` +
      `(or localhost). Open ${secureUrl} instead - the same cockpit, with a ` +
      `working microphone.`,
    secureUrl,
  };
}
