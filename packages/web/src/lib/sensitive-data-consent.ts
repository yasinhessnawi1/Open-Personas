/**
 * The one-time sensitive-data question (D-OWNER-12-10-b, ruling 8).
 *
 * `SENSITIVE_DATA_CONSENT_VERSION` names the explanation in the `sensitiveData` messages
 * (what / why / delete / notNowNote). It is sent with every answer and stored with it, so
 * the record says exactly which text the user saw. Change that wording and change this
 * id: everyone is then asked again, because the answer they gave was to other words. The
 * api accepts only ids it knows (`persona_api.sensitive_data`), so add the new id there in the
 * same change; an api unit test reads this constant and fails if it is not listed.
 */
export const SENSITIVE_DATA_CONSENT_VERSION = "sensitive-data-2026-12-10";

export type SensitiveDataChoice = "agreed" | "declined";

/** Whether the app still has to ask: no answer yet, or one given to older wording. */
export function needsSensitiveDataAnswer(
  profile: SensitiveDataRecord,
): boolean {
  return (
    !profile.sensitive_data_consent ||
    profile.sensitive_data_consent_version !== SENSITIVE_DATA_CONSENT_VERSION
  );
}

/** The part of the profile that records the answer. */
export interface SensitiveDataRecord {
  readonly sensitive_data_consent?: SensitiveDataChoice | null;
  readonly sensitive_data_consent_at?: string | null;
  readonly sensitive_data_consent_version?: string | null;
}

type Listener = (record: SensitiveDataRecord) => void;

const listeners = new Set<Listener>();

/**
 * Tell every open surface that an answer was recorded: the first-message gate (which then
 * lets the composer send) and the Settings card (which then shows the new answer), whichever
 * of them recorded it. One session, one truth, without a second profile read.
 */
export function publishSensitiveDataAnswer(record: SensitiveDataRecord): void {
  for (const listener of listeners) listener(record);
}

/** Listen for recorded answers; returns the unsubscribe. */
export function subscribeSensitiveDataAnswer(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
