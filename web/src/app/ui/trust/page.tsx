import type { Metadata } from "next";
import { RanksPage } from "./RanksPage";

export const metadata: Metadata = { title: "Agent ranks" };
export default function Page() { return <RanksPage />; }
