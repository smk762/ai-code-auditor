import type { Metadata } from "next";
import { PacksPage } from "./PacksPage";

export const metadata: Metadata = { title: "Packs" };
export default function Page() { return <PacksPage />; }
