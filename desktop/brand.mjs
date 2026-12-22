// 只处理便携包中的可执行文件，保留 Electron 运行库原件和版权信息。
import { readFileSync, writeFileSync } from 'node:fs'
import { NtExecutable, NtExecutableResource } from 'pe-library'
import { Data, Resource } from 'resedit'

const [, , source, destination] = process.argv
const { version } = JSON.parse(readFileSync(new URL('package.json', import.meta.url)))
const exe = NtExecutable.from(readFileSync(source))
const resources = NtExecutableResource.from(exe)
const { entries } = resources
const group = Resource.IconGroupEntry.fromEntries(entries)[0]
const icons = Data.IconFile.from(readFileSync(new URL('assets/ruocun.ico', import.meta.url)))
Resource.IconGroupEntry.replaceIconsForResource(entries, group.id, group.lang, icons.icons.map((item) => item.data))
const info = Resource.VersionInfo.fromEntries(entries)[0]
const [major, minor, patch] = version.split('.').map(Number)
info.setFileVersion(major, minor, patch, 0, 1033)
info.setProductVersion(major, minor, patch, 0, 1033)
info.setStringValues(
  { lang: 1033, codepage: 1200 },
  {
    CompanyName: 'RuoCun',
    FileDescription: '若存桌面版',
    ProductName: '若存',
    FileVersion: version,
    ProductVersion: version,
    InternalName: 'RuoCun',
    OriginalFilename: '若存.exe',
  },
)
info.outputToResourceEntries(entries)
resources.outputResource(exe)
writeFileSync(destination, Buffer.from(exe.generate()), { flag: 'wx' })
