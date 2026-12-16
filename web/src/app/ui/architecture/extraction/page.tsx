import type { Metadata } from "next";
import { ExtractionPage } from "./ExtractionPage";

export const metadata: Metadata = { title: "Extraction candidates" };
export default function Page() { return <ExtractionPage />; }
