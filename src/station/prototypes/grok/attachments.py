from station.prototypes.workspace_stage import WorkspaceAttachmentStaging


class GrokAttachments(WorkspaceAttachmentStaging):
    WORKSPACE_ATTACHMENT_DIR = ".station_grok_attachments"
    ATTACHMENT_COPY_LABEL = "Grok attachment"

    async def _build_prompt_payload(self, *, text, attachments, acct_id, chat_id):
        image_paths = []
        manifest_lines = []

        for attachment, staged_path in await self._stage_attachments(
            attachments,
            acct_id=acct_id,
            chat_id=chat_id,
        ):
            if self._is_image_attachment(attachment, local_path=staged_path):
                image_paths.append(staged_path)
                continue
            manifest_lines.append(self._attachment_manifest_line(attachment))

        return self._prompt_with_manifest(text, manifest_lines, product_name="Grok"), image_paths
