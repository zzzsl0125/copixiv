import { uploadWithProgress } from './client'
import type { UploadResponse } from '../types'

export const libraryApi = {
  /**
   * 批量上传本地书籍（Local）。multipart/form-data，字段名固定 `files`。
   * 收 .txt 与 .epub（同一批可混），逐条结果在响应体里；部分成功也是 200，
   * 无文件是 400。
   */
  async uploadFiles(
    files: File[],
    onUploadProgress?: (percent: number) => void,
    authorId?: number | null,
    tags?: string[],
  ): Promise<UploadResponse> {
    const form = new FormData()
    for (const file of files) form.append('files', file)
    if (authorId != null) form.append('author_id', String(authorId))
    if (tags && tags.length > 0) {
      const cleaned = tags.map((t) => t.trim()).filter(Boolean)
      if (cleaned.length > 0) form.append('tags', cleaned.join(','))
    }

    return uploadWithProgress<UploadResponse>('/library/uploads', form, {
      onUploadProgress,
    })
  },
}
