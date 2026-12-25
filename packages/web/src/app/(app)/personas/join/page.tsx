import { getTranslations } from "next-intl/server";
import { PageBody, PageHeader } from "@/components/layout";
import { JoinPersona } from "@/components/sharing/join-persona";

/**
 * Accept or decline an invite to a shared persona. It sits in the app shell, whose
 * sensitive-information question comes first for a person who never answered it.
 */
export default async function JoinPersonaPage() {
  const t = await getTranslations("sharing");
  return (
    <PageBody width="narrow">
      <PageHeader title={t("joinTitle")} />
      <JoinPersona />
    </PageBody>
  );
}
