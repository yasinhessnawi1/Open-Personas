"use client";

import { PanelRightClose, PanelRightOpen } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { ChatCompanion, type ChatCompanionProps } from "./chat-companion";

/** From this width there is room for the hologram beside the conversation. */
const WIDE = "(min-width: 80rem)";
const HIDDEN_KEY = "chat-hologram-hidden";

/** Whether the hologram stands beside the chat. False until the screen is known. */
export function useRoomBeside(): boolean {
  const [wide, setWide] = useState(false);
  useEffect(() => {
    const query = window.matchMedia(WIDE);
    const update = () => setWide(query.matches);
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  return wide;
}

/** The column beside the conversation. The choice to hide it is remembered on
 * this device. */
export function ChatCompanionPanel(props: ChatCompanionProps) {
  const t = useTranslations("hologram");
  const [hidden, setHidden] = useState(
    () => localStorage.getItem(HIDDEN_KEY) === "1",
  );
  const toggle = () => {
    localStorage.setItem(HIDDEN_KEY, hidden ? "0" : "1");
    setHidden(!hidden);
  };
  const Icon = hidden ? PanelRightOpen : PanelRightClose;
  return (
    <aside className={hidden ? "relative w-12" : "relative w-80 shrink-0 p-3"}>
      {hidden ? null : <ChatCompanion {...props} className="size-full" />}
      <Button
        type="button"
        variant={hidden ? "ghost" : "outline"}
        size="icon-sm"
        aria-label={hidden ? t("show") : t("hide")}
        onClick={toggle}
        className={hidden ? "absolute top-3 right-2" : "absolute top-5 right-5"}
      >
        <Icon className="size-4" aria-hidden="true" />
      </Button>
    </aside>
  );
}
