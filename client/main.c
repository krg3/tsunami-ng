/*========================================================================
 * main.c  --  Command-line interface for Tsunami client.
 *
 * This is the main module for the Tsunami file transfer CLI client.
 *
 * Written by Mark Meiss (mmeiss@indiana.edu).
 * Copyright (C) 2002 The Trustees of Indiana University.
 * All rights reserved.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions
 * are met:
 *
 * 1) All redistributions of source code must retain the above
 *    copyright notice, the list of authors in the original source
 *    code, this list of conditions and the disclaimer listed in this
 *    license;
 *
 * 2) All redistributions in binary form must reproduce the above
 *    copyright notice, this list of conditions and the disclaimer
 *    listed in this license in the documentation and/or other
 *    materials provided with the distribution;
 *
 * 3) Any documentation included with all redistributions must include
 *    the following acknowledgement:
 *
 *      "This product includes software developed by Indiana
 *      University`s Advanced Network Management Lab. For further
 *      information, contact Steven Wallace at 812-855-0960."
 *
 *    Alternatively, this acknowledgment may appear in the software
 *    itself, and wherever such third-party acknowledgments normally
 *    appear.
 *
 * 4) The name "tsunami" shall not be used to endorse or promote
 *    products derived from this software without prior written
 *    permission from Indiana University.  For written permission,
 *    please contact Steven Wallace at 812-855-0960.
 *
 * 5) Products derived from this software may not be called "tsunami",
 *    nor may "tsunami" appear in their name, without prior written
 *    permission of Indiana University.
 *
 * Indiana University provides no reassurances that the source code
 * provided does not infringe the patent or any other intellectual
 * property rights of any other entity.  Indiana University disclaims
 * any liability to any recipient for claims brought by any other
 * entity based on infringement of intellectual property rights or
 * otherwise.
 *
 * LICENSEE UNDERSTANDS THAT SOFTWARE IS PROVIDED "AS IS" FOR WHICH
 * NO WARRANTIES AS TO CAPABILITIES OR ACCURACY ARE MADE. INDIANA
 * UNIVERSITY GIVES NO WARRANTIES AND MAKES NO REPRESENTATION THAT
 * SOFTWARE IS FREE OF INFRINGEMENT OF THIRD PARTY PATENT, COPYRIGHT,
 * OR OTHER PROPRIETARY RIGHTS.  INDIANA UNIVERSITY MAKES NO
 * WARRANTIES THAT SOFTWARE IS FREE FROM "BUGS", "VIRUSES", "TROJAN
 * HORSES", "TRAP DOORS", "WORMS", OR OTHER HARMFUL CODE.  LICENSEE
 * ASSUMES THE ENTIRE RISK AS TO THE PERFORMANCE OF SOFTWARE AND/OR
 * ASSOCIATED MATERIALS, AND TO THE PERFORMANCE AND VALIDITY OF
 * INFORMATION GENERATED USING SOFTWARE.
 *========================================================================*/

#include <ctype.h>        /* for the isspace() routine             */
#include <errno.h>
#include <signal.h>
#include <sys/stat.h>
#include <stdlib.h>       /* for *alloc() and free()               */
#include <string.h>       /* for standard string routines          */
#include <unistd.h>       /* for standard Unix system calls        */

#include <tsunami.h>
#include <tsunami-client.h>
#ifdef VSIB_REALTIME
#include "vsibctl.h"
#endif

/*------------------------------------------------------------------------
 * Function prototypes (module scope).
 *------------------------------------------------------------------------*/

void parse_command(command_t *command, char *buffer);


#ifndef VSIB_REALTIME
/* Read one NUL-terminated field from stdin. Returns its length, -1 at end of input,
 * or -2 if it is too long or the input ends inside it. */
static int read_field(char *buffer, size_t size)
{
    size_t length = 0;
    int    c;

    while ((c = getchar()) != EOF) {
        if (c == '\0') {
            buffer[length] = '\0';
            return (int) length;
        }
        if (length + 1 >= size)
            return -2;
        buffer[length++] = (char) c;
    }
    return length == 0 ? -1 : -2;
}


/* For uploads, the partial file of the upload being received sits beside its
 * destination under a name derived from it, so a later attempt finds it and keeps
 * what was saved. It is left in place when a transfer fails or is stopped; the file
 * manager removes it when the file is no longer wanted. */
static char stage_file[4220];

/* Make the folders leading to path, like mkdir -p on its parent. */
static int make_parents(char *path)
{
    char *p;

    for (p = path + 1; *p; ++p) {
        if (*p != '/')
            continue;
        *p = '\0';
        if (mkdir(path, 0777) && errno != EEXIST) {
            fprintf(stderr, "Could not create folder %s: %s\n", path, strerror(errno));
            *p = '/';
            return -1;
        }
        *p = '/';
    }
    return 0;
}

/* The partial file name for a destination: ".NAME.tsunami-ng-part" beside it. */
static int partial_name(const char *destination, char *partial, size_t size)
{
    const char *slash = strrchr(destination, '/');
    const char *name  = slash ? slash + 1 : destination;
    int         length = (int) (name - destination);

    if (!*name || snprintf(partial, size, "%.*s.%s.tsunami-ng-part", length, destination, name) >= (int) size)
        return -1;
    return 0;
}

/* For uploads: refuse an existing destination, create missing folders, and name the
 * partial file beside it, so the finished file can be linked into place in one step. */
static int prepare_stage(const char *destination)
{
    char        parent[4096];
    struct stat info;

    if (!lstat(destination, &info)) {
        fprintf(stderr, "Remote destination already exists: %s\n", destination);
        return -1;
    }
    if (errno != ENOENT) {
        fprintf(stderr, "Could not check %s: %s\n", destination, strerror(errno));
        return -1;
    }
    snprintf(parent, sizeof(parent), "%s", destination);
    if (make_parents(parent))
        return -1;
    if (partial_name(destination, stage_file, sizeof(stage_file))) {
        fprintf(stderr, "Destination name is too long: %s\n", destination);
        return -1;
    }
    return 0;
}

/* Move a fully received upload into place; never replaces a file that appeared meanwhile. */
static int install_stage(ttp_session_t *session, const char *destination)
{
    struct stat info;
    int         result = -1;

    if (lstat(stage_file, &info))
        fprintf(stderr, "Received file is missing: %s\n", strerror(errno));
    else if ((u_int64_t) info.st_size != session->transfer.file_size)
        fprintf(stderr, "Received size differs from the size the sender reported\n");
    else if (link(stage_file, destination))
        fprintf(stderr, "Could not move the file into place at %s: %s\n", destination, strerror(errno));
    else
        result = 0;
    if (result == 0 || errno == EEXIST)
        unlink(stage_file);
    return result;
}

/* "BYTES:SIZE" asks to keep BYTES of the partial file from an earlier attempt at a
 * file of SIZE bytes; empty asks for a fresh start. */
static void parse_resume(const char *text, ttp_parameter_t *parameter)
{
    unsigned long long bytes = 0, size = 0;

    parameter->resume_bytes = parameter->resume_size = 0;
    if (*text && sscanf(text, "%llu:%llu", &bytes, &size) == 2 && bytes <= size) {
        parameter->resume_bytes = bytes;
        parameter->resume_size  = size;
    }
}

/* Batch transfers for file managers: after connecting once, read triples of
 * NUL-terminated fields from stdin (remote filename, local filename, and a resume
 * request, see parse_resume) and fetch each over the same session, so the connection
 * setup is paid once rather than per file. Each file is reported on stderr as
 * BATCH_MARKER START, DONE or FAILED with its number (counting from 0). The session
 * may be unusable after a failed transfer, so FAILED ends the batch. REFUSED fails
 * only its own file: a destination refused before anything is requested, or one
 * that could not be put in place after it arrived.
 *
 * The local file is written in place, never through a link. With install (uploads,
 * run on the receiving side), each local name is the final destination instead: it
 * must not exist, missing folders are created, and the file is received into a
 * partial file beside it and linked into place when complete. */
static int run_batch(ttp_session_t *session, int install)
{
    char         remote[1024], local[4096], resume[64];
    unsigned int index = 0;
    int          length;

    /* Keep the per-file statistics in order with the markers. */
    fflush(stdout);
    if (dup2(STDERR_FILENO, STDOUT_FILENO) < 0)
        return -1;
    setvbuf(stdout, NULL, _IOLBF, 0);
    while ((length = read_field(remote, sizeof(remote))) >= 0) {
        command_t get = {3, {"get", remote, local}};
        if (read_field(local, sizeof(local)) <= 0 || read_field(resume, sizeof(resume)) < 0 ||
            length == 0 || strpbrk(remote, "\r\n") ||
            !strcmp(remote, "*") || !strcmp(remote, TS_DIRLIST_HACK_CMD)) {
            fprintf(stderr, "%s FAILED %u\n", BATCH_MARKER, index);
            return -1;
        }
        parse_resume(resume, session->parameter);
        fprintf(stderr, "%s START %u\n", BATCH_MARKER, index);
        if (install && prepare_stage(local)) {
            fprintf(stderr, "%s REFUSED %u\n", BATCH_MARKER, index++);
            continue;
        }
        if (install)
            get.text[2] = stage_file;
        if (command_get(&get, session) != 0) {
            fprintf(stderr, "%s FAILED %u\n", BATCH_MARKER, index);
            return -1;
        }
        if (install && install_stage(session, local)) {
            fprintf(stderr, "%s REFUSED %u\n", BATCH_MARKER, index++);
            continue;
        }
        fprintf(stderr, "%s DONE %u\n", BATCH_MARKER, index);
        ++index;
    }
    return length == -1 ? 0 : -1;
}


/* Direct argument interface for the terminal file manager. */
static int run_file_manager_command(int argc, const char *argv[],
                                    ttp_parameter_t *parameter)
{
    int listing = !strcmp(argv[1], "--list-files");
    int probe = !strcmp(argv[1], "--probe");
    int install = !strcmp(argv[1], "--receive-batch");
    int batch = install || !strcmp(argv[1], "--download-batch");
    command_t connect = {0};
    ttp_session_t *session;
    const char *secret = getenv("TSUNAMI_NG_PASSPHRASE");
    char *end;
    long port;
    int result;

    if (argc != ((listing || probe || batch) ? 4 : 6)) {
        fprintf(stderr, "Expected host and port, followed by remote and local filenames for downloads.\n");
        return EXIT_FAILURE;
    }
    port = strtol(argv[3], &end, 10);
    if (*end || port < 1 || port > 65535)
        return EXIT_FAILURE;
    if (!listing && !probe && !batch && (!argv[4][0] || strlen(argv[4]) >= 1023 ||
                     strpbrk(argv[4], "\r\n") || !strcmp(argv[4], "*") ||
                     !strcmp(argv[4], TS_DIRLIST_HACK_CMD))) {
        fprintf(stderr, "Filename cannot be requested using the Tsunami protocol.\n");
        return EXIT_FAILURE;
    }
    connect = (command_t){3, {"connect", argv[2], argv[3]}};
    parameter->verbose_yn = 0;
    parameter->transcript_yn = 0;
    parameter->lossless = 1;
    parameter->file_manager = 1;
    if (secret && *secret) {
        parameter->passphrase = strdup(secret);
        if (!parameter->passphrase)
            return EXIT_FAILURE;
    }
    /* The server must be started with --punch whenever this is set. */
    if (!listing && !probe && getenv("TSUNAMI_NG_PUNCH_HOST") && *getenv("TSUNAMI_NG_PUNCH_HOST"))
        parameter->punch_host = getenv("TSUNAMI_NG_PUNCH_HOST");
    /* File managers set this to read transfer progress from stderr. */
    parameter->progress = !listing && !probe && getenv("TSUNAMI_NG_PROGRESS") && *getenv("TSUNAMI_NG_PROGRESS");
    session = command_connect(&connect, parameter);
    if (!session)
        return EXIT_FAILURE;
    if (listing) {
        result = command_dir_output(session, stdout, 1);
        if (fflush(stdout))
            result = -1;
    } else if (probe) {
        result = 0;
    } else if (batch) {
        result = run_batch(session, install);
    } else {
        command_t get = {3, {"get", argv[4], argv[5]}};
        result = command_get(&get, session);
    }
    command_close(NULL, session);
    free(session);
    free(parameter->server_name);
    free(parameter->passphrase);
    return result == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
#endif


/*------------------------------------------------------------------------
 * MAIN PROGRAM
 *------------------------------------------------------------------------*/
int main(int argc, const char *argv[])
{
    command_t        command;                           /* the current command being processed */
    char             command_text[MAX_COMMAND_LENGTH];  /* the raw text of the command         */
    ttp_session_t   *session = NULL;
    ttp_parameter_t  parameter;
   
    int argc_curr       = 1;                            /* command line argument currently to be processed */
    char *ptr_command_text = &command_text[0];
   
    /* reset the client */
    memset(&parameter, 0, sizeof(parameter));
    reset_client(&parameter);

#ifndef VSIB_REALTIME
    if (argc > 1 && (!strcmp(argv[1], "--list-files") || !strcmp(argv[1], "--probe") ||
                     !strcmp(argv[1], "--download-file") || !strcmp(argv[1], "--download-batch") ||
                     !strcmp(argv[1], "--receive-batch")))
        return run_file_manager_command(argc, argv, &parameter);
#endif

    /* show version / build information */
    #ifdef VSIB_REALTIME
    fprintf(stderr, "Tsunami Realtime Client for protocol rev %X\nRevision: %s\nCompiled: %s %s\n"
                    "   /dev/vsib VSIB accesses mode is %d, gigabit=%d, 1pps embed=%d, sample skip=%d\n",
            PROTOCOL_REVISION, TSUNAMI_CVS_BUILDNR, __DATE__ , __TIME__,
            vsib_mode, vsib_mode_gigabit, vsib_mode_embed_1pps_markers, vsib_mode_skip_samples);
    #else
    fprintf(stderr, "Tsunami Client for protocol rev %X\nRevision: %s\nCompiled: %s %s\n",
            PROTOCOL_REVISION, TSUNAMI_CVS_BUILDNR, __DATE__ , __TIME__);    
    #endif

    /* while the command loop is still running */   
    while (1) {

      /* retrieve the user's commands */
      if (argc<=1 || argc_curr>=argc) {
         
         /* present the prompt */
         fprintf(stdout, "tsunami> ");
         fflush(stdout);
         /* read next command */
         
         if (fgets(command_text, MAX_COMMAND_LENGTH, stdin) == NULL) {
            error("Could not read command input");
         }
         
      } else {
         
         // severe TODO: check that command_text appends do not over flow MAX_COMMAND_LENGTH...
         
         /* assemble next command from command line arguments */
         for ( ; argc_curr<argc; argc_curr++) {
            // zero argument commands
            if (!strcasecmp(argv[argc_curr], "close") || !strcasecmp(argv[argc_curr], "quit") 
                || !strcasecmp(argv[argc_curr], "exit") || !strcasecmp(argv[argc_curr], "bye")
                || !strcasecmp(argv[argc_curr], "help") || !strcasecmp(argv[argc_curr], "dir")) { 
               strcpy(command_text, argv[argc_curr]);
               argc_curr += 1;
               break; 
            } 
            // single argument commands
            if (!strcasecmp(argv[argc_curr], "connect")) {
               if (argc_curr+1 < argc) {
                  strcpy(ptr_command_text, argv[argc_curr]);
                  strcat(command_text, " ");
                  strcat(command_text, argv[argc_curr+1]);
               } else {
                  fprintf(stderr, "Connect: no host specified\n"); 
                  exit(1);
               }
               argc_curr += 2;
               break;
            }
            if (!strcasecmp(argv[argc_curr], "get")) {
               if (argc_curr+1 < argc) {
                  strcpy(ptr_command_text, argv[argc_curr]);
                  strcat(command_text, " ");
                  strcat(command_text, argv[argc_curr+1]);
               } else {
                  fprintf(stderr, "Get: no file specified\n"); 
                  exit(1);
               }
               argc_curr += 2;
               break;
            }
            // double argument commands
            if (!strcasecmp(argv[argc_curr], "set")) {
               if (argc_curr+2 < argc) {
                  strcpy(ptr_command_text, argv[argc_curr]);
                  strcat(command_text, " ");
                  strcat(command_text, argv[argc_curr+1]);
                  strcat(command_text, " ");
                  strcat(command_text, argv[argc_curr+2]);
               } else {
                  fprintf(stderr, "Connect: no host specified\n"); 
                  exit(1);
               }
               argc_curr += 3;
               break;
            }
            // unknown commands, skip
            fprintf(stderr, "Unsupported command console command: %s\n", argv[argc_curr]);
         }
         
      }

      /* parse the command */
      parse_command(&command, command_text);

      /* make sure we have at least one word */
      if (command.count == 0)
         continue;
         
      /* dispatch on the command type */
           if (!strcasecmp(command.text[0], "close"))             command_close  (&command, session);
      else if (!strcasecmp(command.text[0], "connect")) session = command_connect(&command, &parameter);
      else if (!strcasecmp(command.text[0], "get"))               command_get    (&command, session);
      else if (!strcasecmp(command.text[0], "dir"))               command_dir    (&command, session);
      else if (!strcasecmp(command.text[0], "help"))              command_help   (&command, session);
      else if (!strcasecmp(command.text[0], "quit"))              command_quit   (&command, session);
      else if (!strcasecmp(command.text[0], "exit"))              command_quit   (&command, session);
      else if (!strcasecmp(command.text[0], "bye"))               command_quit   (&command, session);
      else if (!strcasecmp(command.text[0], "set"))               command_set    (&command, &parameter);
      else
          fprintf(stderr, "Unrecognized command: '%s'.  Use 'HELP' for help.\n\n", command.text[0]);
    }

    /* if we're here, we shouldn't be */
    return 1;
}


/*------------------------------------------------------------------------
 * void parse_command(command_t *command, char *buffer);
 *
 * Given a buffer containing the text of a command, replaces the
 * whitespace with null terminators and fills the given command
 * structure with pointers to the words in the command.
 *------------------------------------------------------------------------*/
void parse_command(command_t *command, char *buffer)
{
    /* reset the count */
    command->count = 0;

    /* skip past initial whitespace */
    while (isspace(*buffer) && *buffer)
	++buffer;

    /* while we have command text left and not too many words */
    while ((command->count < MAX_COMMAND_WORDS) && *buffer) {

	/* save the start of the word */
	command->text[command->count++] = buffer;

	/* advance to the next whitespace (or the end) */
	while (*buffer && !isspace(*buffer))
	    ++buffer;

	/* convert the whitespace to terminators */
	while (*buffer && isspace(*buffer))
	    *(buffer++) = '\0';
    }
}


/*========================================================================
 * $Log: main.c,v $
 * Revision 1.10  2008/05/25 15:37:24  jwagnerhki
 * file client merge
 *
 * Revision 1.9  2007/12/07 18:10:28  jwagnerhki
 * cleaned away 64-bit compile warnings, used tsunami-client.h
 *
 * Revision 1.8  2007/08/22 14:07:30  jwagnerhki
 * build 27: first implementation of client dir command
 *
 * Revision 1.7  2007/05/31 09:32:03  jwagnerhki
 * removed some signedness warnings, added Mark5 server devel start code
 *
 * Revision 1.6  2006/12/05 15:24:50  jwagnerhki
 * now noretransmit code in client only, merged rt client code
 *
 * Revision 1.5  2006/12/04 14:45:33  jwagnerhki
 * added more proper TSUNAMI_CVS_BUILDNR, added exit and bye commands to client
 *
 * Revision 1.4  2006/10/19 07:26:51  jwagnerhki
 * clients now show proto version and build nr
 *
 * Revision 1.3  2006/10/16 09:08:19  jwagnerhki
 * added command get
 *
 * Revision 1.2  2006/09/08 11:59:36  jwagnerhki
 * quick hack to allow commands as arguments already from shell side
 *
 * Revision 1.1.1.1  2006/07/20 09:21:18  jwagnerhki
 * reimport
 *
 * Revision 1.1  2006/07/10 12:26:51  jwagnerhki
 * deleted unnecessary files
 *
 */
