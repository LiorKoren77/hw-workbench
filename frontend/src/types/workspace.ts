export interface FileNode {
  name: string;
  path: string;
  kind: "file" | "dir";
  children: FileNode[];
}

export interface ClockDomain {
  name: string;
  freq_mhz: number;
}

export interface SoCBlock {
  id: string;
  type: string;
  clock: string;
  role: "master" | "slave" | "bridge";
  bus: string;
  base_addr?: string | null;
  size?: string | null;
}

export interface SoCSpec {
  name: string;
  clocks: ClockDomain[];
  blocks: SoCBlock[];
}
