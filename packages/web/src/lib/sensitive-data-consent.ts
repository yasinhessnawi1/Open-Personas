/**
 * The one-time sensitive-data question (D-OWNER-12-10-b, ruling 8).
 *
 * `SENSITIVE_DATA_CONSENT_VERSION` names the explanation in the `sensitiveData` messages
 * (what / why / delete / notNowNote). It is sent with every answer and stored with it, so
 * the record says exactly which text the user saw. Change that wording and change this
 * id: everyone is then asked again, because the answer they gave was to other words.
 */
export const SENSITIVE_DATA_CONSENT_VERSION = "sensitive-data-2026-12-10";

export type SensitiveDataChoice = "agreed" | "declined";

/** Whether the app still has to ask: no answer yet, or one given to older wording. */
export function needsSensitiveDataAnswer(profile: {
  readonly sensitive_data_consent?: SensitiveDataChoice | null;
  readonly sensitive_data_consent_version?: string | null;
}): boolean {
  return (
    !profile.sensitive_data_consent ||
    profile.sensitive_data_consent_version !== SENSITIVE_DATA_CONSENT_VERSION
  );
}
