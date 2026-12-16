import type { Metadata } from "next";
import { FindingPage } from "../FindingPage";

export const metadata: Metadata = { title: "Finding" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ id: "_" }];
export default function Page() { return <FindingPage />; }
