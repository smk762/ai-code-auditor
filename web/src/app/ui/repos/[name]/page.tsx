import type { Metadata } from "next";
import { RepoPage } from "../RepoPage";

export const metadata: Metadata = { title: "Repo" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ name: "_" }];
export default function Page() { return <RepoPage />; }
