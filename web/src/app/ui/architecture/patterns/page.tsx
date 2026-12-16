import type { Metadata } from "next";
import { PatternsPage } from "./PatternsPage";

export const metadata: Metadata = { title: "Pattern proposals" };
export default function Page() { return <PatternsPage />; }
