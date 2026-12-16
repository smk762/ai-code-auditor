import type { Metadata } from "next";
import { RunPage } from "../RunPage";

export const metadata: Metadata = { title: "Run" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ id: "_" }];
export default function Page() { return <RunPage />; }
