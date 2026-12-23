// Request custody stays outside the auth store to avoid an import cycle.
let generation = 0;
// The token of the sign-in this page shows. The auth store writes it; every
// request reads it here. The browser's storage is shared by all pages and holds
// the latest sign-in of any of them, so it is not what a request is sent with.
let pageToken: string | null = null;
const requestCredentials = new WeakMap<Response, { generation: number; token: string | null }>();

export function advanceAuthGeneration(): number {
  return ++generation;
}

export function isCurrentAuthGeneration(observed: number): boolean {
  return observed === generation;
}

export function currentAuthGeneration(): number {
  return generation;
}

export function getPageToken(): string | null {
  return pageToken;
}

/** For the auth store only: the page's token always is the one in its state. */
export function setPageToken(token: string | null): void {
  pageToken = token;
}

/** Associate the response with the credential sent, before any asynchronous work. */
export async function authFetch(input: string, init?: RequestInit): Promise<Response> {
  const authorization = new Headers(init?.headers).get("Authorization");
  const credential = {
    generation,
    token: authorization?.startsWith("Bearer ") ? authorization.slice(7) : null,
  };
  const response = await fetch(input, init);
  requestCredentials.set(response, credential);
  return response;
}

export function responseOwnsCredential(response: Response, token: string | null): boolean {
  const credential = requestCredentials.get(response);
  return credential !== undefined && credential.token !== null &&
    credential.token === token && isCurrentAuthGeneration(credential.generation);
}
