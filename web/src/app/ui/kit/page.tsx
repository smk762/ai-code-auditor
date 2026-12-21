import type { Metadata } from "next";
import { KitPage } from "./KitPage";

export const metadata: Metadata = { title: "UI kit" };
export default function Page() { return <KitPage />; }
