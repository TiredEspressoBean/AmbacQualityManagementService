import { clsx, type ClassValue } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/** A count with its noun: "1 part", "3 parts", or `many` where the plural isn't +s
 *  ("2 rollbacks", plural(n, "entry", "entries")). */
export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`
}

export function getCookie(name: string): string | undefined | null {
  const value = document.cookie.match("(^|;)\\s*" + name + "\\s*=\\s*([^;]+)")
  return value ? value.pop() : null
}