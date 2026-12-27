// ============================================================================
// messageLength.ts — the length limit of one chat message.
//
// The server refuses a longer message (CHAT_MESSAGE_MAX_CHARACTERS in
// web/sessions/schemas.py; test_message_length_contract.py compares the two
// numbers). The page says so before it sends and never shortens the text: a
// `maxLength` on the field would cut a paste without a word.
//
// Both sides count whole characters. A JavaScript string's `length` counts an
// emoji as 2, so it is not the count shown or compared here.
// ============================================================================

/** The most characters of one chat message. */
export const MESSAGE_MAX_CHARACTERS = 10_000;

/** From this length on, the page shows the count. */
const MESSAGE_COUNT_SHOWN_FROM = 9_000;

/** What the user can do about a message over the limit. */
export const MESSAGE_TOO_LONG =
  "This message is too long to send. Shorten it, or use Upload file to attach the long text as a file.";

/** The same for a suggestion that a button sends: the user has no text to shorten there. */
export const SUGGESTION_TOO_LONG =
  "This suggestion is too long to send. Ask Composer for the change in your own words.";

export function messageCharacters(text: string): number {
  let count = 0;
  for (const _character of text) count += 1;
  return count;
}

/** The first `limit` whole characters of the text; `slice` could end inside an emoji. */
export function leadingCharacters(text: string, limit: number): string {
  if (text.length <= limit) return text;
  let units = 0;
  let count = 0;
  for (const character of text) {
    if (count === limit) return text.slice(0, units);
    units += character.length;
    count += 1;
  }
  return text;
}

export function isMessageTooLong(text: string): boolean {
  // `length` is never below the count, so ordinary messages are not walked.
  return text.length > MESSAGE_MAX_CHARACTERS && messageCharacters(text) > MESSAGE_MAX_CHARACTERS;
}

/** The count to show for the text that would be sent, or null while it is well below the limit. */
export function messageLengthCount(text: string): string | null {
  if (text.length < MESSAGE_COUNT_SHOWN_FROM) return null;
  const count = messageCharacters(text);
  if (count < MESSAGE_COUNT_SHOWN_FROM) return null;
  return `${count.toLocaleString("en")} of ${MESSAGE_MAX_CHARACTERS.toLocaleString("en")} characters`;
}
