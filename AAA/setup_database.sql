/* Creates the AAA database and the destination table for the YTD CSV files. */
IF DB_ID(N'AAA') IS NULL
    CREATE DATABASE AAA;
GO
USE AAA;
GO
IF OBJECT_ID(N'dbo.PaymentData', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.PaymentData
    (
        PaymentDataId BIGINT IDENTITY(1,1) NOT NULL,
        [Month]       VARCHAR(20)   NOT NULL,
        [Name]        NVARCHAR(200) NOT NULL,
        [Payment]     DECIMAL(18,2) NOT NULL,
        SourceFolder  NVARCHAR(128) NULL,
        SourceFile    NVARCHAR(260) NULL,
        LoadedAtUtc   DATETIME2(3)  NOT NULL CONSTRAINT DF_PaymentData_LoadedAtUtc DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_PaymentData PRIMARY KEY CLUSTERED (PaymentDataId)
    );

    CREATE NONCLUSTERED INDEX IX_PaymentData_Month ON dbo.PaymentData([Month]);
    CREATE NONCLUSTERED INDEX IX_PaymentData_Name  ON dbo.PaymentData([Name]);
END
GO
SELECT DB_NAME() AS CurrentDb, OBJECT_ID(N'dbo.PaymentData') AS TableObjectId;
GO
