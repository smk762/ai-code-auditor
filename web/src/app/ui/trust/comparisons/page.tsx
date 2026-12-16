import type { Metadata } from "next";
import { ComparisonsPage } from "./ComparisonsPage";

export const metadata: Metadata = { title: "Comparisons" };
export default function Page() { return <ComparisonsPage />; }
