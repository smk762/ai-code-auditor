import type { Metadata } from "next";
import { CandidatePage } from "../CandidatePage";

export const metadata: Metadata = { title: "Extraction candidate" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ id: "_" }];
export default function Page() { return <CandidatePage />; }
