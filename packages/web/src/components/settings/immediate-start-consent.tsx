"use client";

/**
 * The buyer's request for an immediate start (D-OWNER-12-10-b, ruling 7).
 *
 * A consumer may withdraw from a digital service within 14 days, and the service may
 * start inside that window only when the buyer asks for it. This box is that request:
 * required, unticked by default, and its label states the withdrawal right and the refund
 * rule before anything is bought (see-then-grant). The api refuses a purchase without it
 * (422) and stamps it on what Stripe creates.
 *
 * The label text is versioned server-side as `WITHDRAWAL_CONSENT_VERSION`
 * (`persona_api.billing.consent`). Changing the wording means changing that id too, so
 * each record names the text the buyer actually saw.
 */
export interface ImmediateStartConsentProps {
  /** The label, already translated: the exact text the buyer agrees to. */
  readonly label: string;
  readonly checked: boolean;
  readonly disabled?: boolean;
  readonly onChange: (checked: boolean) => void;
  /** `data-slot` of the wrapping label, so each surface can be found in tests. */
  readonly slot: string;
}

export function ImmediateStartConsent({
  label,
  checked,
  disabled = false,
  onChange,
  slot,
}: ImmediateStartConsentProps) {
  return (
    <label
      className="type-caption mt-3 flex max-w-prose items-start gap-2.5 text-muted-foreground"
      data-slot={slot}
    >
      <input
        type="checkbox"
        className="mt-0.5"
        required
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span>{label}</span>
    </label>
  );
}
