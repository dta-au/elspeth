import { useAuthStore } from "@/stores/authStore";

/**
 * Put `token` where a completed sign-in on this page leaves it: in the auth
 * store, which is what the page's requests are sent with, and in the storage
 * that all pages of the browser share. No request is made.
 */
export function signThisPageIn(token: string): void {
  localStorage.setItem("auth_token", token);
  useAuthStore.setState({ token });
}
