/** WebSocket credential transport shared by every browser socket (BUG-TOKEN-003).
 *
 *  A browser cannot attach an ``Authorization`` header to a WebSocket, so the
 *  old code put the token in the query string - and uvicorn writes the full
 *  request target to the access log, handing console takeover to anyone with
 *  the log file. Browsers DO let a page choose the offered subprotocols, and no
 *  access log records them, so the credential rides there instead:

 *    new WebSocket(url, wsProtocols(token))
 *
 *  The server echoes ``bayaan.v1`` and reads ``bayaan.token.<token>``.
 */
export const BAYAAN_SUBPROTOCOL = "bayaan.v1";
export const TOKEN_SUBPROTOCOL_PREFIX = "bayaan.token.";

export function wsProtocols(token?: string | null): string[] {
  const list = [BAYAAN_SUBPROTOCOL];
  if (token) list.push(`${TOKEN_SUBPROTOCOL_PREFIX}${token}`);
  return list;
}
